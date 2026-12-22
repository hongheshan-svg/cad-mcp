"""Choose work instructions from design evidence, independently of CAD execution."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from pydantic import ValidationError

from .errors import CadError, SPEC_INVALID
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.part import ExtrudeBase, ShaftBase, SheetMetalBase, WeldmentBase
from .library import Library

Spec = PartSpec | AssemblySpec | DrawingSpec
Activity = Literal["new-design", "process-line", "riser-stack", "riser-fastening", "learn-method", "pass-guide", "guide-mount", "pickup-plate", "revision", "edit-existing", "release", "batch", "bom", "assembly-order",
               "linear", "rotary", "pickup", "ports", "cylinder-duty", "metering", "slot-adjustment", "slot-fastening", "slot-pattern", "arc-slot", "pivot-joint", "pivot-access",
               "pivot-removal", "slide-register", "register-drive", "face-drive", "drive-project", "trunnion", "pitch-link", "pitch-design", "clevis-design", "socket-access", "service-route", "service-search", "part-comparison", "assembly-change", "axial-restraint",
               "adjuster", "adjuster-plate", "slot-inset", "recessed-travel", "recessed-plate", "backed-joint", "backed-loads", "backed-patterns", "pin-bracing", "captive-pins", "pin-service", "snapshot-assembly",
               "ecn-configurations", "configuration-fit", "tube-member", "tube-shift", "return-panel", "panel-insert", "mount-search", "counterbore-joint", "saddle-joint",
               "pivot-sweep", "pivot-context", "pivot-withdrawal", "saved-envelope", "slide-support", "landing-stand", "beam-hook",
               "joint-preload", "joint-loads", "rotary-drive", "rotary-options", "edge-stock", "channel-plate", "radial-pockets",
               "linear-chain", "mount-shift", "pin-span", "dovetail", "slide-drive", "traverse-layout", "selection",
               "screw-substitution", "screw-seat", "tap-overlap", "assembly-revision", "balloon-clearance",
               "screw-mixups", "side-locator", "ring-plate", "flange-plate", "mate-plate", "through-fastening",
               "spanner-sleeve", "socket-catalog", "feed-buffer", "buffer-rack", "buffer-withdrawal", "parallel-fingers",
               "finger-imprint", "round-centering", "grip-drive", "switch-plate", "tab-gauge", "inline-mount",
               "pusher-joint", "stepped-flange", "captive-flange", "flange-fasteners", "socket-drive", "flange-assembly",
               "assembly-step"]
_ACTIVITIES = {
    "assembly-step": (["assembly#总装 STEP 与装配规格逐件复核"], ["cad_verify_assembly_step"]),
    "flange-assembly": (["plate#浮动接头法兰试装与明细", "plate#法兰紧固件与内六角工具"],
                        ["cad_plan_flange_assembly", "cad_prepare_flange_assembly", "cad_build_part",
                         "cad_build_assembly", "cad_verify_assembly_step", "cad_build_drawing", "cad_prepare_review"]),
    "socket-drive": (["plate#内六角共用量规复核", "design-priorities#选型比较"],
                     ["cad_check_socket_drive", "cad_compare_selection"]),
    "flange-fasteners": (["plate#法兰紧固件与内六角工具", "plate#由底板和接头设计法兰",
                          "design-priorities#选型比较"],
                         ["cad_design_captive_flange", "cad_screen_flange_fasteners", "cad_compare_selection"]),
    "captive-flange": (["plate#由底板和接头设计法兰", "design-priorities#选型比较"],
                       ["cad_design_captive_flange", "cad_build_part", "cad_build_drawing",
                        "cad_export", "cad_prepare_review"]),
    "stepped-flange": (["plate#双向沉孔圆法兰", "design-priorities#选型比较"],
                       ["cad_inspect_joint_bores", "cad_rebuild_stepped_flange", "cad_build_part",
                        "cad_build_drawing", "cad_prepare_review"]),
    "pusher-joint": (["motion#浮动工件与推件越程", "motion#换型与双端压紧", "motion#带侧向接口的杆端调整",
                      "design-priorities#选型比较"],
                     ["cad_inspect_joint_bores", "cad_plan_indexed_transfer", "cad_plan_pusher_changeover",
                      "cad_check_screw_motion", "cad_check_port_seat", "cad_plan_radial_seat", "cad_build_assembly",
                      "cad_check_interference", "cad_build_drawing", "cad_prepare_review"]),
    "inline-mount": (["pneumatic#多站共用直通阀安装板", "design-priorities#选型比较"],
                     ["cad_plan_metering", "cad_plan_port_transfer", "cad_design_inline_mount", "cad_design_indexed_mount",
                      "cad_measure_mounting_seats", "cad_check_indexed_hardware", "cad_trial_seat_extension",
                      "cad_build_part", "cad_build_assembly", "cad_check_seated_rotation",
                      "cad_build_drawing", "cad_prepare_review"]),
    "tab-gauge": (["station-plan#端部凸台分档试验板", "design-priorities#选型比较"],
                  ["cad_plan_tab_gauge", "cad_build_part", "cad_build_drawing", "cad_prepare_review"]),
    "switch-plate": (["station-plan#轴向检测开关试验板", "design-priorities#选型比较"],
                     ["cad_plan_switch_plate", "cad_build_part", "cad_build_drawing", "cad_prepare_review"]),
    "grip-drive": (["grip-drive", "design-priorities#选型比较"],
                   ["cad_check_guide_travel", "cad_measure_mass_frame", "cad_screen_grip_drive", "cad_plan_buffer_rack",
                    "cad_build_part", "cad_build_drawing", "cad_export", "cad_build_assembly",
                    "cad_read_assembly_structure", "cad_check_interference", "cad_export_bom"]),
    "round-centering": (["station-plan#圆腔双轴定心"],
                        ["cad_plan_round_centering", "cad_plan_buffer_rack", "cad_check_interference"]),
    "finger-imprint": (["motion#一个零件中有多个分动实体", "motion#双孔安装面的平行气爪",
                        "motion#从产品反算夹爪仿形试件", "design-priorities#选型比较"],
                       ["cad_read_assembly_structure", "cad_plan_translation_cycle", "cad_plan_finger_imprint",
                        "cad_compare_transfer_rests"]),
    "parallel-fingers": (["station-plan#平行夹指张开试装", "station-plan#空筒撤出与横移",
                          "design-priorities#选型比较", "assembly"],
                         ["cad_compare_jaw_sets", "cad_check_jaw_changeover", "cad_design_parallel_jaws",
                          "cad_plan_buffer_rack", "cad_read_assembly_structure",
                          "cad_check_interference", "cad_prepare_review"]),
    "buffer-withdrawal": (["station-plan#空筒撤出与横移", "station-plan#分筒底座与竖直取放", "assembly"],
                          ["cad_plan_buffer_rack", "cad_read_assembly_structure", "cad_check_interference",
                           "cad_prepare_review"]),
    "buffer-rack": (["station-plan#分筒底座与竖直取放", "assembly", "design-priorities#选型比较"],
                    ["cad_plan_feed_buffer", "cad_plan_buffer_rack", "cad_preflight_sw_queue", "cad_prepare_review"]),
    "feed-buffer": (["station-plan#按换批配方反算备料容量", "design-priorities#选型比较"],
                    ["cad_plan_process_line", "cad_plan_feed_buffer", "cad_preflight_sw_queue", "cad_prepare_review"]),
    "socket-catalog": (["station-plan#内六角螺钉目录与实装质量", "design-priorities#选型比较"],
                       ["cad_screen_socket_catalog", "cad_inspect_socket_step", "cad_plan_socket_group", "cad_check_socket_drive",
                        "cad_plan_handoff_assembly", "cad_build_checked", "cad_prepare_review"]),
    "spanner-sleeve": (["sleeve#带扳手平面的配作轴套", "design-priorities#选型比较"],
                       ["cad_inspect_spanner_flats", "cad_plan_spanner_sleeve", "cad_preflight_sw_queue",
                        "cad_prepare_review"]),
    "through-fastening": (["plate#双面穿板紧固试装", "design-priorities#选型比较"],
                          ["cad_plan_through_fastening", "cad_plan_catalog_fastening", "cad_inspect_fastener_step",
                           "cad_prepare_catalog_assembly", "cad_verify_catalog_assembly",
                           "cad_preflight_sw_queue", "cad_prepare_review"]),
    "mate-plate": (["plate#按实测通孔生成配套板", "design-priorities#选型比较"],
                   ["cad_plan_mate_plate", "cad_preflight_sw_queue", "cad_prepare_review"]),
    "flange-plate": (["plate#四角切边等分通孔板", "design-priorities#选型比较"],
                     ["cad_plan_flange_plate", "cad_preflight_sw_queue", "cad_prepare_review"]),
    "ring-plate": (["plate#单圈等分通孔环板", "design-priorities#选型比较"],
                   ["cad_plan_ring_plate", "cad_preflight_sw_queue", "cad_prepare_review"]),
    "guide-mount": (["design-transfer#多规格产品与工艺原文", "design-transfer#直通导向的安装接口",
                     "counterbore-joint#盲孔牙深与底孔分开取证", "counterbore-joint#新设计的通孔与螺钉组合",
                     "design-priorities#选型比较"],
                    ["cad_plan_product_family", "cad_plan_counterbore_joint", "cad_compare_selection",
                     "cad_preflight_sw_queue",
                     "cad_check_mounting_coverage", "cad_check_counterbore_shoulders", "cad_check_interference",
                     "cad_prepare_review", "cad_check_drawing_set"]),
    "pickup-plate": (["design-transfer#多规格产品与工艺原文", "design-transfer#双吸盘落点与偏置安装板",
                      "design-transfer#双吸盘偏载与候选比较",
                      "design-priorities#选型比较"],
                     ["cad_measure_mass_frame", "cad_plan_product_family", "cad_plan_face_delta", "cad_measure_face_clearance",
                      "cad_plan_opposed_ports", "cad_compare_selection", "cad_preflight_sw_queue",
                      "cad_prepare_review", "cad_check_drawing_set"]),
    "pass-guide": (["design-transfer#直通导向试件", "design-transfer#多规格产品与工艺原文"],
                   ["cad_plan_product_family", "cad_plan_pass_guide", "cad_plan_workflow", "cad_preflight_sw_queue"]),
    "riser-fastening": (["station-plan#双板与等高立板试排", "station-plan#双向沉孔试装",
                         "station-plan#由存档螺钉复核孔径和装拆",
                         "counterbore-joint#盲孔牙深与底孔分开取证", "design-transfer#从产品与工艺开始设计",
                         "design-priorities#选型比较"],
                        ["cad_plan_process_line", "cad_compare_selection", "cad_preflight_sw_queue",
                         "cad_check_mounting_coverage", "cad_check_counterbore_shoulders",
                         "cad_read_assembly_structure", "cad_check_interference",
                         "cad_prepare_review", "cad_check_drawing_set"]),
    "riser-stack": (["station-plan#工序交接与共用上下料节拍", "station-plan#双板与等高立板试排",
                     "station-plan#合件前后高度与首次接触",
                     "station-plan#从产品底面试排三点承托",
                     "design-transfer#从产品与工艺开始设计"],
                    ["cad_plan_process_line", "cad_preflight_sw_queue", "cad_read_assembly_structure",
                     "cad_check_interference", "cad_prepare_review", "cad_check_drawing_set"]),
    "process-line": (["station-plan#工序交接与共用上下料节拍", "station-plan#从流程图试排工序并比对指定路径",
                      "station-plan#按节拍拆分同步工位",
                      "station-plan#多规格产品驱动工位排布",
                      "station-plan#从产品底面试排三点承托",
                      "design-transfer#从产品与工艺开始设计"],
                     ["cad_plan_process_line", "cad_read_station_inputs", "cad_plan_product_family", "cad_plan_station",
                      "cad_plan_handoff_assembly", "cad_prepare_handoff_assembly", "cad_verify_handoff_assembly",
                      "cad_preflight_sw_queue", "cad_prepare_review"]),
    "new-design": (["main-flow", "design-priorities#选型比较"],
                   ["cad_get_conventions", "cad_list_targets", "cad_get_capabilities", "cad_project_begin",
                    "cad_project_get", "cad_project_put", "cad_project_check", "cad_project_expand",
                    "cad_change_begin", "cad_build_checked", "cad_validate", "cad_check_interference",
                    "cad_verify_drawing", "cad_export_bom", "cad_prepare_review", "cad_change_commit"]),
    "learn-method": (["design-transfer#从样本提炼通用方法", "design-transfer#迁移验证"],
                     ["cad_find_similar", "cad_plan_file_learning", "cad_plan_saved_learning", "cad_plan_assembly_learning",
                      "cad_plan_pair_learning", "cad_recheck_placed_solids", "cad_trial_axial_adjustment", "cad_plan_learning_delta",
                      "cad_plan_workflow", "cad_compile_project_brief", "cad_preflight_sw_queue"]),
    "screw-mixups": (["counterbore-joint#螺钉长度防错", "bom#序号圆与尺寸线净距", "design-priorities#选型比较"],
                     ["cad_read_assembly_structure", "cad_check_interference", "cad_prepare_review",
                      "cad_check_screw_mixups", "cad_build_drawing", "cad_check_balloon_clearance",
                      "cad_compare_selection"]),
    "balloon-clearance": (["bom#序号圆与尺寸线净距"], ["cad_prepare_review", "cad_check_balloon_clearance",
                                                      "cad_edit_existing"]),
    "assembly-revision": (["bom#装配改版复核", "revision", "design-priorities#选型比较"],
                          ["cad_plan_assembly_revision", "cad_read_assembly_structure", "cad_check_interference",
                           "cad_check_drawing_set", "cad_check_drawing_views", "cad_check_rebound_prints",
                           "cad_check_assembly_revision",
                           "cad_compare_selection"]),
    "tap-overlap": (["counterbore-joint#按螺孔组复核整套装配干涉", "design-priorities#选型比较"],
                    ["cad_read_assembly_structure", "cad_check_interference", "cad_audit_tap_overlaps",
                     "cad_screen_thread_fit"]),
    "screw-seat": (["service-route#按实测螺钉加深沉孔", "counterbore-joint", "design-priorities#选型比较"],
                   ["cad_measure_screw_geometry", "cad_read_assembly_structure", "cad_plan_screw_seat",
                    "cad_check_interference", "cad_compare_selection"]),
    "screw-substitution": (["service-route#按支承面试换螺钉", "design-priorities#选型比较"],
                           ["cad_read_assembly_structure", "cad_check_screw_substitution",
                            "cad_check_interference", "cad_compare_selection"]),
    "selection": (["design-priorities#选型比较"], ["cad_compare_selection"]),
    "traverse-layout": (["station-plan#横移机构重排与换型", "design-priorities#选型比较"],
                        ["cad_plan_guided_axis", "cad_plan_axis_setting", "cad_plan_coupled_axis", "cad_plan_port_transfer",
                         "cad_plan_traverse_layout",
                         "cad_prepare_traverse_rail", "cad_check_guide_travel",
                         "cad_plan_cylinder_tools", "cad_plan_installed_cylinder_tools", "cad_plan_damper_setting",
                         "cad_capture_assembly_trial", "cad_prepare_cylinder_pose", "cad_build_assembly", "cad_build_drawing", "cad_read_assembly_structure",
                         "cad_check_interference", "cad_prepare_review"]),
    "slide-drive": (["station-plan#单导轨驱动线与压紧增量", "joint-loads", "design-priorities#选型比较"],
                    ["cad_check_guide_travel", "cad_read_assembly_structure", "cad_measure_mass_frame", "cad_prepare_moving_mass",
                     "cad_plan_slide_drive", "cad_compare_selection"]),
    "dovetail": (["dovetail"], ["cad_review_mate_notes", "cad_read_pdf_deviations", "cad_screen_dovetail", "cad_check_interference"]),
    "pin-span": (["pin-span", "mount-search"], ["cad_plan_pin_span", "cad_plan_pin_reset", "cad_check_interference"]),
    "revision": (["revision"], ["cad_set_project_parameters"]),
    "edit-existing": (["edit-existing", "archive"], ["cad_inspect_existing"]),
    "part-comparison": (["part-comparison"], ["cad_compare_part_properties", "cad_compare_step_change",
                                             "cad_learn_span_driver", "cad_trial_native_resize", "cad_balance_span_pair",
                                             "cad_trial_pin_relief", "cad_review_step_groups"]),
    "return-panel": (["sheet-metal"], ["cad_review_return_panel"]),
    "panel-insert": (["sheet-metal#穿板件与开口配合"], ["cad_check_panel_insert"]),
    "assembly-change": (["part-comparison#装配变更逐体核对"], ["cad_compare_assembly_change"]),
    "axial-restraint": (["motion#轴向保持与接触变化"], ["cad_check_axial_restraint"]),
    "adjuster": (["motion#双向止推调节螺钉"], ["cad_plan_adjuster_travel", "cad_trial_adjuster_relief"]),
    "adjuster-plate": (["motion#调节座试板建模与复核"], ["cad_design_adjuster_plate", "cad_plan_trial_project"]),
    "slot-inset": (["motion#对称腰孔内移与留杆行程"], ["cad_trial_slot_inset", "cad_plan_trial_project"]),
    "recessed-travel": (["motion#沉槽与配套螺孔的共同行程"], ["cad_check_recessed_slot_travel"]),
    "recessed-plate": (["motion#双层沉槽板重建"], ["cad_rebuild_recessed_plate", "cad_plan_trial_project"]),
    "backed-joint": (["motion#实心背板与螺钉止底"], ["cad_screen_backed_joint", "cad_compare_selection"]),
    "backed-loads": (["motion#背板连接偏载试算"], ["cad_review_backed_joint_loads"]),
    "backed-patterns": (["motion#配对新制孔距试验"], ["cad_trial_backed_patterns", "cad_compare_selection"]),
    "pin-bracing": (["motion#对置靠销与横向分担"], ["cad_trial_pin_bracing", "cad_compare_selection"]),
    "captive-pins": (["motion#背装凸缘靠销"], ["cad_trial_captive_pins", "cad_compare_selection"]),
    "pin-service": (["motion#背装销的检修路径"], ["cad_compare_pin_service", "cad_compare_selection"]),
    "snapshot-assembly": (["assembly#多状态固定试装"], ["cad_plan_snapshot_assembly", "cad_build_snapshot_assembly"]),
    "ecn-configurations": (["bom#变更单与保存构型"], ["cad_check_ecn_configurations", "cad_plan_ecn_drawings"]),
    "configuration-fit": (["assembly#同一装配的多构型占位核查"],
                          ["cad_capture_configuration_fit", "cad_compare_configuration_fit"]),
    "tube-member": (["frame#矩形管分壁开孔"], ["cad_rebuild_tube_member"]),
    "tube-shift": (["frame#矩形管孔组横移"], ["cad_rebuild_tube_member", "cad_plan_tube_shift"]),
    "side-locator": (["precision#侧靠定位销", "design-priorities#选型比较"],
                     ["cad_read_assembly_structure", "cad_find_locator_interfaces", "cad_measure_side_locators",
                      "cad_compare_selection"]),
    "mount-search": (["mount-search", "assembly-interface-checks#安装面孔轴配对"],
                     ["cad_search_mounting_poses", "cad_check_mount_reversal", "cad_plan_mount_key", "cad_screen_mount_play",
                      "cad_check_bore_growth"]),
    "release": (["release"], ["cad_validate", "cad_prepare_review"]),
    "batch": (["batch"], ["cad_drawing_capacity", "cad_build_checked", "cad_review_build_retries", "cad_build_history",
                          "cad_plan_trial_project", "cad_preflight_sw_queue", "cad_draw_parallel"]),
    "edge-stock": (["edge-stock"], ["cad_plan_edge_stock", "cad_plan_counterbore_pads", "cad_validate"]),
    "channel-plate": (["plate#从安装孔列反求开口导向座", "counterbore-joint#已装配的盲孔连接",
                       "pneumatic-screen#按工序分段核对气缸",
                       "design-priorities#选型比较"],
                      ["cad_read_station_inputs", "cad_design_channel_plate", "cad_check_port_bank", "cad_check_bank_stroke",
                       "cad_check_bank_reversal", "cad_inspect_saved_coupler", "cad_check_fork_drive",
                       "cad_preflight_sw_queue", "cad_plan_blind_fastening",
                       "cad_validate"]),
    "linear-chain": (["linear-chain"], ["cad_plan_linear_chain"]),
    "mount-shift": (["mount-shift", "assembly-interface-checks#安装面孔轴配对"],
                    ["cad_plan_mount_shift", "cad_check_mounting_coverage", "cad_check_interference"]),
    "radial-pockets": (["radial-pockets", "rotary-options", "linear-chain"],
                       ["cad_plan_linear_chain", "cad_plan_radial_pockets", "cad_validate", "cad_compare_rotary_payloads"]),
    "bom": (["bom"], ["cad_export_bom", "cad_plan_drawing_reuse", "cad_check_drawing_set",
                      "cad_check_drawing_tree", "cad_check_drawing_tree_views"]),
    "assembly-order": (["station-plan#分组预装与直线装入"], ["cad_plan_assembly_order"]),
    "socket-access": (["socket-access", "station-plan#分组预装与直线装入"],
                      ["cad_plan_socket_access", "cad_plan_socket_sweep", "cad_plan_assembly_order"]),
    "service-route": (["service-route", "station-plan#分组预装与直线装入"],
                      ["cad_plan_service_route", "cad_check_screw_routes", "cad_plan_assembly_order"]),
    "service-search": (["service-route", "service-search"],
                       ["cad_search_service_route", "cad_plan_service_route", "cad_check_interference"]),
    "linear": (["motion", "assembly-interface-checks#核对行程和工件表面"],
               ["cad_plan_linear_clearance", "cad_plan_translation_cycle"]),
    "rotary": (["motion", "assembly-interface-checks#回转净距"], ["cad_plan_rotary_clearance"]),
    "pivot-sweep": (["motion#独立转轴与实体全程净距"], ["cad_check_pivot_sweep", "cad_fit_end_clearance"]),
    "pivot-context": (["motion#局部改型与外围固定件"], ["cad_check_pivot_sweep", "cad_check_pivot_context"]),
    "pivot-withdrawal": (["motion#停门后抽出载荷"],
                         ["cad_check_pivot_sweep", "cad_check_pivot_context", "cad_check_pivot_withdrawal"]),
    "saved-envelope": (["motion#原生零件保存包络"], ["cad_read_sw_part_bounds"]),
    "slide-support": (["motion#等高滑移与支承交接"], ["cad_check_slide_support"]),
    "landing-stand": (["motion#等高滑移与支承交接", "motion#落地承接架试算"],
                      ["cad_check_slide_support", "cad_plan_landing_stand", "cad_build_checked"]),
    "beam-hook": (["motion#落地承接架试算", "motion#可拆梁钩与工具空间"],
                  ["cad_plan_landing_stand", "cad_plan_beam_hook", "cad_inspect_socket_step", "cad_plan_socket_group",
                   "cad_check_pivot_withdrawal", "cad_build_checked"]),
    "rotary-drive": (["rotary-drive", "joint-loads"], ["cad_measure_mass_frame", "cad_plan_rotary_drive", "cad_plan_index_cycle", "cad_plan_cam_index", "cad_plan_rotary_layout"]),
    "rotary-options": (["rotary-drive", "rotary-options"],
                       ["cad_measure_mass_frame", "cad_plan_rotary_drive", "cad_compare_rotary_options",
                        "cad_compare_rotary_groups", "cad_compare_rotary_payloads"]),
    "pickup": (["motion", "pickup-motion"], ["cad_plan_transfer"]),
    "ports": (["pneumatic"], ["cad_check_ports", "cad_check_port_seat", "cad_check_screw_motion",
                              "cad_plan_port_spacing", "cad_plan_port_order"]),
    "metering": (["pneumatic#气缸双向节流与直通调速阀", "pneumatic-screen"],
                 ["cad_plan_metering", "cad_plan_port_transfer", "cad_screen_pneumatic_duties"]),
    "cylinder-duty": (["pneumatic-screen", "motion"], ["cad_screen_pneumatic_duties", "cad_read_station_inputs"]),
    "slot-adjustment": (["slot-adjustment"], ["cad_plan_slot_layout", "cad_calc", "cad_check_slot_readback"]),
    "pitch-design": (["slot-adjustment#俯仰调节链反算", "design-priorities#选型比较"],
                     ["cad_plan_pitch_design", "cad_build_link_gauge", "cad_compare_selection"]),
    "clevis-design": (["slot-adjustment#双耳座改型", "design-priorities#选型比较"],
                      ["cad_plan_clevis_design", "cad_read_clevis_review", "cad_build_clevis_trial", "cad_build_jaw_finger_trial", "cad_compare_selection"]),
    "pitch-link": (["slot-adjustment#双销拉杆联动", "design-priorities#选型比较"],
                   ["cad_check_pitch_link", "cad_check_trunnion", "cad_compare_selection"]),
    "trunnion": (["slot-adjustment#双肋俯仰与外管限位", "design-priorities#选型比较"],
                 ["cad_check_trunnion", "cad_compare_selection"]),
    "drive-project": (["slot-adjustment#微调项目联算", "design-priorities#选型比较"],
                      ["cad_plan_drive_project", "cad_build_drive_project", "cad_compare_selection"]),
    "face-drive": (["slot-adjustment#端槽与扁位工具空间", "design-priorities#选型比较"],
                   ["cad_check_face_drive", "cad_compare_selection", "cad_preflight_sw_queue"]),
    "register-drive": (["slot-adjustment#调整螺杆与轴向窜动", "design-priorities#选型比较"],
                       ["cad_check_register_drive", "cad_compare_selection", "cad_preflight_sw_queue"]),
    "slide-register": (["slot-adjustment#切向调节与浮动销", "design-priorities#选型比较"],
                       ["cad_fit_slide_register", "cad_compare_selection"]),
    "pivot-removal": (["service-route#保持上层固定并撤出下层", "design-priorities#选型比较"],
                      ["cad_plan_pivot_removal", "cad_compare_selection"]),
    "pivot-access": (["slot-adjustment#原位检修与配板改型", "design-priorities#选型比较"],
                     ["cad_revise_pivot_access", "cad_compare_selection", "cad_preflight_sw_queue"]),
    "pivot-joint": (["slot-adjustment#双孔定心与中心紧固", "design-priorities#选型比较"],
                    ["cad_design_pivot_joint", "cad_compare_selection", "cad_preflight_sw_queue"]),
    "arc-slot": (["slot-adjustment#同心圆弧槽与共同转角", "design-priorities#选型比较"],
                 ["cad_inspect_arc_slots", "cad_design_arc_mate", "cad_compare_selection", "cad_preflight_sw_queue"]),
    "slot-pattern": (["slot-adjustment", "slot-fastening"],
                     ["cad_plan_slot_pattern_motion", "cad_design_slot_bridge", "cad_design_adjustable_plate",
                      "cad_review_plate_installation",
                      "cad_plan_plate_access", "cad_plan_plate_fasteners", "cad_review_plate_duty",
                      "cad_inspect_fastener_step", "cad_plan_slot_joint",
                      "cad_check_slot_readback", "cad_build_checked"]),
    "slot-fastening": (["slot-adjustment", "mounting", "slot-fastening"], ["cad_plan_slot_joint", "cad_calc"]),
    "saddle-joint": (["counterbore-joint#夹片折弯与盲孔试配", "design-priorities#选型比较"],
                     ["cad_plan_saddle_joint", "cad_screen_thread_fit", "cad_check_interference"]),
    "counterbore-joint": (["mounting", "counterbore-joint"],
                          ["cad_plan_counterbore_joint", "cad_plan_common_screws", "cad_measure_screw_geometry",
                           "cad_measure_screw_gauges", "cad_check_interference",
                           "cad_check_screw_readback"]),
    "joint-preload": (["mounting", "counterbore-joint", "joint-preload"],
                      ["cad_plan_counterbore_joint", "cad_screen_joint_preload", "cad_check_interference"]),
    "joint-loads": (["mounting", "counterbore-joint", "joint-loads", "joint-preload"],
                    ["cad_prepare_moving_mass", "cad_collect_moving_mass", "cad_measure_mass_frame", "cad_plan_joint_loads", "cad_screen_joint_preload"]),
}


# 旧工具 → 能力库里做同一计算的方法。精简目录没有旧工具时改推荐方法。
_METHOD_OF = {
    "cad_plan_spacer": "method/spacer-select", "cad_plan_slot_layout": "method/slot-layout",
    "cad_screen_dovetail": "method/dovetail-clearance", "cad_screen_pneumatic_duties": "method/pneumatic-duties",
    "cad_plan_station": "method/station-plan", "cad_plan_linear_chain": "method/linear-chain",
    "cad_screen_joint_preload": "method/joint-preload", "cad_screen_thread_fit": "method/thread-fit",
    "cad_screen_mount_play": "method/mount-play",
}


def scope_plan(plan: dict, available: frozenset[str]) -> dict:
    """只推荐当前工具目录里调得到的：目录没有的改指能力库方法，能力库也没有的不推荐，只计数。"""
    for section in (plan["activities"], *plan["objects"]):
        missing = [t for t in section["suggested_tools"] if t not in available]
        section["suggested_tools"] = [t for t in section["suggested_tools"] if t in available]
        via = [_METHOD_OF[t] for t in missing if t in _METHOD_OF and "cad_run" in available]
        if via:
            section["via_library"] = [{"call": "cad_run", "id": i, "input": "cad_describe"} for i in via]
        if unreachable := len(missing) - len(via):
            section["full_only"] = unreachable
    if any("full_only" in s for s in (plan["activities"], *plan["objects"])):
        plan["note"] = ("full_only 是本目录调不到的工具数；专题里依赖它们的步骤需要全部工具模式（--tool-profile full），"
                        "做不了的报告工程师，不能记为通过。")
    return plan


def parse_specs(rows: list[dict[str, Any]]) -> list[Spec]:
    """Reuse the build schemas without repeating three huge schemas in every tool listing."""
    specs = []
    for i, row in enumerate(rows):
        kinds = [model for key, model in (("base", PartSpec), ("components", AssemblySpec), ("model", DrawingSpec))
                 if key in row]
        if len(kinds) != 1:
            raise CadError(SPEC_INVALID, f"specs[{i}] 需要可识别的零件、装配或工程图规格")
        try:
            specs.append(kinds[0].model_validate(row))
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            field = ".".join(map(str, error["loc"]))
            raise CadError(SPEC_INVALID, f"specs[{i}].{field}: {error['msg']}") from exc
    return specs


class _Advice:
    def __init__(self):
        self.topics: dict[str, list[str]] = {}
        self.tools: dict[str, None] = {}
        self.pending: list[dict[str, str]] = []

    def add(self, topic, evidence, *tools):
        reasons = self.topics.setdefault(topic, [])
        reasons.append(evidence)
        self.tools.update(dict.fromkeys(tools))

    def review(self, field, reason):
        self.pending.append({"field": field, "reason": reason})

    def report(self):
        return {"reasons": self.topics, "suggested_tools": list(self.tools), "pending": self.pending}


def _library_item(a: _Advice, library: Library, code: str, field: str, *, installed: bool):
    item = library.items.get(code.partition("?")[0])
    if item is None:
        a.review(field, "库中未登记，核对型号、用途和安装接口")
        return
    if item.get("threads") or item.get("mount"):
        a.add("mounting", field)
    if item.get("fits"):
        a.add("precision", field)
    if item.get("design_role") == "pneumatic_cylinder":
        a.add("pneumatic", field)
        if installed:
            a.add("motion", field)
            a.add("pneumatic-screen", field, "cad_screen_pneumatic_duties")
            a.review(field, "核对实际作用方式、压力、载荷、行程和端位后再做工况初筛")


def _part(a: _Advice, part: PartSpec, library: Library):
    base = part.base
    if isinstance(base, ShaftBase):
        a.add("shaft", "base.type")
        for field in ("bores", "flange_holes", "end_holes", "cross_holes", "center_holes"):
            if getattr(base, field):
                a.add("sleeve" if field in ("bores", "flange_holes") else "shaft-holes", f"base.{field}")
        if any(bore.spline for bore in base.bores):
            a.add("spline", "base.bores[].spline")
        if any(step.tolerance or step.diameter_tolerance for step in base.steps):
            a.add("precision", "base.steps")
        for field in ("bores", "cross_holes", "end_holes"):
            if any(h.tolerance for h in getattr(base, field)):
                a.add("precision", f"base.{field}")
        if base.end_tapers:
            a.add("project-workflow#轴端锥面与同轴孔", "base.end_tapers")
    elif isinstance(base, SheetMetalBase):
        a.add("sheet-metal", "base.type")
        if base.open_tray and base.open_tray.end_holes:
            a.add("holes", "base.open_tray.end_holes")
    elif isinstance(base, WeldmentBase):
        a.add("frame", "base.type")
        for i, plate in enumerate(base.plates):
            if plate.holes:
                a.add("holes", f"base.plates[{i}].holes")
                if any(h.tolerance for h in plate.holes):
                    a.add("precision", f"base.plates[{i}].holes")
    elif isinstance(base, ExtrudeBase) and not part.gear:
        a.add("plate", "base.type")
    if part.gear:
        a.add("gear", "gear")
        if part.gear.bore_spline:
            a.add("spline", "gear.bore_spline")
    if part.casting or part.category == "casting":
        a.add("casting", "casting" if part.casting else "category")
    for field in ("auto_precision", "datums", "tolerances", "roughness", "heat_treatment"):
        if getattr(part, field):
            a.add("precision", field)
    for i, feature in enumerate(part.features):
        path = f"features[{i}]"
        if feature.feature == "hole":
            a.add("holes", path)
            if feature.drill_point_angle is not None and feature.type in ("simple", "clearance", "tapped"):
                a.add("holes#钻尖极限与攻牙余量", path, "cad_screen_drill_limits")
                if (feature.at is None and isinstance(base, ExtrudeBase) and base.profile.shape == "rect"
                        and not base.profile.corner_radius and all(f.feature == "hole" for f in part.features)):
                    a.add("holes#钻削进退刀与孔间横移", path, "cad_plan_drill_route")
                if (feature.drill_point_breakthrough and feature.type == "simple" and feature.at is None
                        and feature.chamfer is None and feature.diameter_tolerance and feature.pilot_depth_tolerance
                        and isinstance(base, ExtrudeBase) and base.profile.shape == "rect"
                        and not base.profile.corner_radius and all(f.feature == "hole" for f in part.features)
                        and sum(f.drill_point_breakthrough for f in part.features) == 1):
                    a.add("holes#钻孔避让垫板", path, "cad_plan_drill_backing")
            if feature.type == "slot":
                a.add("project-workflow#孔槽到成品轮廓的净距", path + ".type")
            if feature.tolerance or feature.diameter_tolerance:
                a.add("precision", path)
            if (feature.type == "simple" and feature.diameter_tolerance and feature.face == "top"
                    and len(feature.positions or []) == 2 and any(
                        h.feature == "hole" and h.type in ("counterbore", "clearance") and h.face == "top"
                        and len(h.positions or []) >= 2 for h in part.features)):
                a.add("precision#双圆销定位", path, "cad_screen_locator_pair")
        elif feature.feature == "mount":
            a.add("holes", path)
            a.add("mounting", path)
            _library_item(a, library, feature.item, path + ".item", installed=False)
        elif feature.feature == "pocket":
            if feature.width_tolerance:
                a.add("plate", path + ".width_tolerance", "cad_plan_groove_options", "cad_plan_groove_joint")
            if feature.width_tolerance or feature.floor_thickness_tolerance:
                a.add("precision", path)
            if feature.profile.shape == "slot":
                a.add("project-workflow#孔槽到成品轮廓的净距", path + ".profile")
        elif feature.feature in ("gear", "spline"):
            a.add(feature.feature, path)


def _assembly(a: _Advice, spec: AssemblySpec, library: Library):
    a.add("assembly", "components", "cad_check_interference")
    if spec.mounting_sites:
        a.add("mounting", "mounting_sites", "cad_check_mounting_coverage")
        a.add("assembly-interface-checks#安装面孔轴配对", "mounting_sites")
    if spec.insert_sites:
        a.add("mounting", "insert_sites")
        a.add("assembly-interface-checks#量测安装接口", "insert_sites")
    if spec.parameter_links:
        a.add("revision", "parameter_links")
    if spec.bom_extras:
        a.add("bom", "bom_extras")
    for i, component in enumerate(spec.components):
        path = f"components[{i}].source"
        kind, _, source = component.source.partition(":")
        if kind == "lib":
            _library_item(a, library, source, path, installed=True)
        elif kind == "file":
            a.add("assembly-interface-checks#量测安装接口", path)
            if source.lower().endswith(".sldprt"):
                a.add("assembly#原生零件与 STEP 对应关系", path, "cad_check_native_step")
            a.review(path, "外部文件仅有引用，需确认实际构型、用途和配套接口")


def advice(spec: Spec, library: Library, *, drawing_model: Spec | None = None) -> _Advice:
    a = _Advice()
    if isinstance(spec, PartSpec):
        _part(a, spec, library)
    elif isinstance(spec, AssemblySpec):
        _assembly(a, spec, library)
    else:
        if isinstance(drawing_model, AssemblySpec):
            a.add("assembly", "model", "cad_check_interference")
            if spec.bom_table or spec.balloons:
                a.add("bom", "bom_table" if spec.bom_table else "balloons", "cad_check_bom_scope")
        elif isinstance(drawing_model, PartSpec):
            a.add("drawing", "model")
        else:
            a.review("model", "未提供被绘模型，无法确定零件图、装配图和适用特征")
        if spec.hole_table is True or spec.centered_slot_grid:
            a.add("holes", "centered_slot_grid" if spec.centered_slot_grid else "hole_table")
        for field in ("overall_plus_minus_mm", "overall_deviations_mm", "edge_distances", "hole_midplane_offset"):
            if getattr(spec, field):
                a.add("precision", field)
        a.tools.update(dict.fromkeys(["cad_verify_drawing", "cad_prepare_review"]))
    return a


def _name(spec: Spec) -> str:
    return spec.name or (f"{spec.model}_DRW" if isinstance(spec, DrawingSpec) else "")


def plan_workflow(specs: list[Spec], library: Library, *, activities: list[Activity] | None = None,
                  targets: list[str] | None = None) -> dict:
    """Collect only the specified targets and their dependencies, once per definition."""
    models = {_name(spec): spec for spec in specs}
    before_specs = not models and bool(activities) and set(activities) <= {
        "pivot-removal", "slide-register", "register-drive", "face-drive", "drive-project", "trunnion", "pitch-link", "pitch-design", "clevis-design",
        "arc-slot", "pivot-joint", "pivot-access", "slot-pattern", "adjuster", "adjuster-plate", "slot-inset", "recessed-travel", "recessed-plate", "backed-joint", "backed-loads", "backed-patterns", "pin-bracing", "captive-pins", "pin-service", "snapshot-assembly",
        "ecn-configurations", "configuration-fit", "return-panel", "part-comparison", "pivot-sweep", "panel-insert", "assembly-change", "axial-restraint", "saddle-joint",
        "tube-member", "tube-shift", "pivot-context", "pivot-withdrawal", "saved-envelope", "slide-support", "landing-stand", "beam-hook",
        "new-design", "process-line", "riser-stack", "riser-fastening", "learn-method", "pass-guide", "guide-mount", "pickup-plate",
        "channel-plate", "metering", "inline-mount", "ports", "pusher-joint", "stepped-flange", "captive-flange", "flange-fasteners", "socket-drive", "flange-assembly", "assembly-step",
        "ring-plate", "flange-plate", "mate-plate", "through-fastening", "spanner-sleeve", "mount-search", "socket-catalog", "feed-buffer", "buffer-rack", "buffer-withdrawal", "parallel-fingers", "finger-imprint", "round-centering", "grip-drive"}
    if (not models and not before_specs) or len(models) != len(specs) or any(not name.strip() for name in models):
        raise CadError(SPEC_INVALID, "请提供非空规格列表，模型名和图名须唯一且非空")
    if targets is not None and (not targets or set(targets) - models.keys()):
        raise CadError(SPEC_INVALID, "targets 应为已提供的模型名或图名，省略时规划所有规格")
    requested = _Advice()
    if before_specs:
        requested.review("specs", "尚未核对模型特征。形成候选规格后重新规划，不能据此出图放行。")
    for task in dict.fromkeys(activities or []):
        if task not in _ACTIVITIES:
            raise CadError(SPEC_INVALID, f"未知设计任务 {task}")
        topics, tools = _ACTIVITIES[task]
        for topic in topics:
            requested.add(topic, task, *tools)
    if {"part-comparison", "socket-access"} <= set(activities or []):
        requested.add("socket-access", "part-comparison", "cad_measure_socket")
    if {"part-comparison", "counterbore-joint"} <= set(activities or []):
        requested.add("part-comparison#反面沉孔的引线和视向", "counterbore-joint", "cad_review_counterbore_faces")
    if {"counterbore-joint", "socket-access"} <= set(activities or []):
        requested.add("socket-access", "counterbore-joint", "cad_plan_socket_trial")

    graph = TopologicalSorter()
    plans: dict[str, _Advice] = {}
    queue = list(reversed(targets if targets is not None else list(models)))
    while queue:
        name = queue.pop()
        if name in plans:
            continue
        spec = models[name]
        parent = models.get(spec.model) if isinstance(spec, DrawingSpec) else None
        if isinstance(parent, DrawingSpec):
            raise CadError(SPEC_INVALID, f"{name} 不能以工程图作为模型")
        plans[name] = a = advice(spec, library, drawing_model=parent)
        deps = []
        if parent is not None:
            deps.append(spec.model)
        if isinstance(spec, AssemblySpec):
            if "revision" in (activities or []):
                a.add("revision", "assembly", "cad_plan_assembly_revision")
            if len({c.id for c in spec.components}) != len(spec.components):
                raise CadError(SPEC_INVALID, f"{name} 的组件实例编号重复")
            for i, component in enumerate(spec.components):
                prefix, _, child = component.source.partition(":")
                if prefix not in ("part", "asm"):
                    continue
                if child not in models:
                    a.review(f"components[{i}].source", f"未提供 {child} 的规格，不能推断下级特征")
                elif models[child].kind != ("part" if prefix == "part" else "assembly"):
                    raise CadError(SPEC_INVALID, f"{name} 引用的 {child} 与来源类型不符")
                else:
                    deps.append(child)
        graph.add(name, *dict.fromkeys(deps))
        queue.extend(reversed(deps))

    try:
        order = list(graph.static_order())
    except CycleError as exc:
        raise CadError(SPEC_INVALID, f"装配引用成环 {exc.args[1]}") from exc
    topics = dict.fromkeys(topic for name in order for topic in plans[name].topics)
    topics.update(dict.fromkeys(requested.topics))
    return {"ok": True, "status": "guidance_only", "topics": list(topics), "activities": requested.report(),
            "objects": [{"name": name, "kind": models[name].kind, **plans[name].report()} for name in order],
            "pending_count": len(requested.pending) + sum(len(a.pending) for a in plans.values())}
