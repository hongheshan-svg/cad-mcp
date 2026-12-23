# 精简分类清单（待审，未动手）

core 外 336 个工具分四类。机器可读版：scratchpad 的 `slim_plan.json`（逐工具：类别、组、理由、行数、可删模块、引用它的文档；另有方法定义、可删模块清单、文档分类）。

## 总量

| 类 | 含义 | 工具 | server.py 里的工具函数行 |
|---|---|---:|---:|
| A | 保留原样 | 76 | 756 |
| B | 转成通用方法 | 45 | 486 |
| C | 下线 | 182 | 2172 |
| D | 拿不准 | 33 | 363 |

| 结果 | D 全部保留 | D 全部下线 |
|---|---:|---:|
| 可删模块行（现共 267327） | 66971 | 76958 |
| 剩余模块行（另减工具函数约 2658 行） | 197698 | 187348 |
| full 目录工具数（现 376） | 149 | 116 |

**比原先说的 9.7 万行少。** 那个数是“core 和主流程文档之外能走到的行”，其中包括 A 类平台能力和被保留代码引用着的模块。
现在按“删掉后剩余代码仍能导入”算，是 6.7～7.7 万行。另有 service.py 里只服务下线工具的方法没有计入。
静态分析按方法名过近似，行数是估计值。

## B：转成能力库方法（22 个）

统一做法：登记到 `registry/methods.py`，用 `cad_find` / `cad_run` 调用，旧工具随后删除，不加 MCP 工具。“保留行”是计算模块现有行数（不含其依赖），转的时候还要去掉旧结构字段。

| method/ | 名称 | 输入 → 输出 | 合并的旧工具 | 保留模块（行） | 跟着留的测试 |
|---|---|---|---|---|---|
| takt-buffer | 节拍与备料数量 | 节拍、停机/换批时间、单件占位 → 每道备料数、缓冲位数 | plan_feed_buffer、plan_process_line | feed_buffer（456） | buffer_rack、design_workflow、feed_buffer_sizing、process_line |
| gripper-retention | 夹持力与失压保持（并入 method/gripper-grip） | 质量、重心偏距、加速度、摩擦、失压曲线 → 单指力余量、可保持时间 | screen_grip_drive | grip_loss（75） | grip_drive、grip_loss |
| jaw-contact | 平行夹爪开口与接触面 | 产品外形宽度与公差、定位误差、气爪行程 → 开口、接触面积下界、多品种共用分组（需新写，旧代码只借算法） | compare_jaw_sets、design_parallel_jaws | 新写 | 无，需补 |
| linear-sweep | 直线行程净距 | 包围盒、运动轴、行程 → 接触区间、漏检位置 | plan_linear_clearance | linear_clearance（162） | 无，需补 |
| rotary-sweep | 回转/开合净距 | 包围盒、轴线、角度范围 → 最小净距、冲突角 | plan_rotary_clearance、check_pivot_sweep | rotary_clearance、pivot_sweep（380） | design_workflow、lift_access、pivot_context、pivot_sweep… |
| service-path | 检修拆出路径 | 刚性子组包围盒、固定件、允许方向 → 分段路径或待核 | plan_service_route、search_service_route | service_route、service_search（435） | 无，需补 |
| tool-access | 轴向装拆空间 | 沉孔/螺钉、工具分层外径、邻件盒 → 可直入直退的工具 | plan_socket_access、plan_socket_sweep、plan_axial_access | socket_access、socket_sweep、axial_neighbors（648） | screw_removal、socket_measurement |
| wrench-swing | L 形扳手换位空间 | 孔位、扳手尺寸、邻件 → 可整周/换位/不可 | plan_hex_key | hex_key（206） | 无，需补 |
| screw-length | 螺钉长度与沉孔 | 夹持厚度链、螺纹/底孔深、候选螺钉 → 长度、啮合、露出、共用规格（合并盲孔/通孔/沉孔/侧孔五个） | plan_counterbore_joint、plan_common_screws、plan_blind_fastening、plan_through_fastening、plan_side_fastening | counterbore_joint、blind_fastening、through_fastening（1677） | fastener_step、hex_trial、through_fastening、through_preload |
| bolt-group | 螺栓组偏心载荷 | 孔位、载荷点与方向、惯性载荷 → 单钉受力 | plan_joint_loads | joint_loads（225） | joint_loads、through_preload |
| slot-adjust | 长槽调节量与锁紧 | 目标调节范围、固定孔位、板边 → 槽向、槽长、余壁 | plan_slot_joint、plan_slot_pattern_motion、design_adjustable_plate | slot_joint、slot_pattern_motion、adjustable_plate（745） | adjustable_plate、design_workflow、plate_duty、plate_fasteners… |
| hole-pattern-pose | 孔组定位与防装反 | 两件孔组坐标、间隙 → 可装姿态、反装可能、错位量 | search_mounting_poses、plan_mount_key、check_mount_reversal、screen_locator_pair | mount_search、mount_key（339） | 无，需补 |
| rotary-drive | 惯量与回转/分度驱动 | 各件质量惯量与位姿、转角、节拍 → 惯量、力矩、功率 | plan_rotary_drive、plan_index_cycle、plan_cam_index、prepare_moving_mass | rotary_drive、index_cycle、cam_index、moving_mass（702） | cam_index、design_workflow、index_cycle、rotary_drive |
| slide-drive | 直线导轨驱动力与载荷 | 质量、重心、驱动线位置、加速度 → 驱动力、导轨力矩 | plan_slide_drive | slide_drive、rail_loads（229） | design_workflow、slide_drive |
| damper-duty | 缓冲器初筛 | 速度、质量、推力、频次、目录能力 → 合格型号 | screen_damper_duty | damper_duty（157） | damper_duty |
| support-reactions | 支承反力与倾覆 | 支点坐标、载荷与重心 → 反力上下界、是否离地 | check_support_envelope、check_slide_support | support_envelope、slide_support（269） | slide_support、support_envelope |
| drill-limits | 钻深与余壁极限 | 端面间距、钻径、钻尖角、深度公差 → 钻尖余壁、出口直径、连续孔壁上限 | screen_drill_limits、screen_thread_wall | drill_limits（282） | thread_fit |
| fitting-spacing | 接头旋入空间与装入顺序 | 接头转动包络、孔位 → 最小孔距、装入顺序 | plan_port_spacing、plan_port_order | port_spacing、port_seat、learn.port_order（347） | design_workflow、port_order、port_seat、port_spacing |
| assembly-order | 装配顺序可行性 | 装配树、各件终位包围盒、紧固件 → 最早受阻步骤 | plan_assembly_order | assembly_order（142） | screw_removal |
| option-compare | 四项标准方案比选 | 候选的安全/成本/制造/安装指标与证据 → 排序与否决理由（只保留排序部分） | compare_selection | selection_order（63） | design_workflow、selection |
| transfer-stroke | 取放行程与导向直驱闭合 | 取放点坐标、缸与导轨参数 → 轴行程、候选缸、行程窗口 | plan_transfer、plan_guided_axis | transfer、guided_axis（570） | 无，需补 |
| variant-supports | 多规格产品共用支承与导向落点 | 各规格产品 STEP 与姿态 → 共用支承点、导向销位置 | plan_product_support、plan_product_guides | learn.product_guides（284） | 无，需补 |

需要重写而不只是搬：jaw-contact、takt-buffer、option-compare、variant-supports（现有输入绑定旧结构或旧工序数据）。

## A：保留原样

| 组 | 数 | 工具（省略 cad_ 前缀） |
|---|---:|---|
| SW 重连、目标与接口 | 3 | reconnect_sw select_target get_interface |
| 并行与批量出图、批次复查 | 6 | drawing_capacity preflight_sw_queue draw_parallel plan_trial_project build_history review_build_retries |
| 恢复与补图 | 4 | restore_part restore_part_drawing build_missing_part_drawings build_missing_drawings |
| 改已有模型与参数改版 | 8 | inspect_existing edit_existing open_existing change_writeback set_project_parameters move_plate_holes doc_structure build_frame |
| 发布、导出、交付包 | 3 | export_release pack_release receive_delivery |
| 审图复核链路 | 14 | prepare_review_copy check_review_copy plan_drawing_reuse check_drawing_set check_drawing_tree check_balloon_clearance check_drawing_views check_drawing_tree_views check_rebound_prints check_assembly_revision check_bom_scope plan_assembly_revision check_mounting_coverage check_counterbore_shoulders |
| 对账与变更单 | 17 | check_ecn_configurations plan_ecn_drawings compare_part_properties compare_step_change compare_assembly_change compare_structures verify_assembly_step check_native_step compare_step_slots check_occurrence_poses audit_assembly_identities plan_definition_review plan_assembly_breakdown check_subassembly_exports check_supply_boundaries review_step_groups review_material_batch |
| 装配与质量只读回读、整机分批 | 6 | read_assembly_structure read_balloon_children collect_moving_mass measure_mass_frame plan_machine_work read_machine_work |
| 学习现有项目（scan→draft→approve 及查询） | 15 | plan_learning_delta plan_file_learning plan_saved_learning plan_pair_learning plan_assembly_learning compare_part_family inspect_sw_part_links read_pdf_deviations read_pdf_bom review_mate_notes review_model_numbers trace_creo_drawing find_creo_screws find_similar learn_span_driver |

另外保留：适配器、core 工具、模板 sizing、release / step_delivery、mock/SW/Creo 出图依赖的模块。

## C：下线

| 组（被谁覆盖；未写覆盖者＝只服务旧结构，没有替代） | 数 | 可删模块行 | 工具 |
|---|---:|---:|---|
| 被现有能力库方法覆盖（method/station-plan、pneumatic-duties、spacer-select、linear-chain、dovetail-clearance、joint-preload、thread-fit、mount-play、slot-layout） | 9 | 0 | plan_station screen_pneumatic_duties plan_spacer plan_linear_chain screen_dovetail screen_joint_preload screen_thread_fit screen_mount_play plan_slot_layout |
| 被主流程覆盖（cad_project_begin/put/check） | 5 | 1587 | read_station_inputs plan_station_supports compile_drawing_studies compile_project_brief check_process_order |
| 被机构模板覆盖（four-post-support） | 3 | 779 | plan_support measure_support check_support |
| 旧夹爪/夹指结构与其试建 | 9 | 11017 | check_jaw_changeover prepare_gripper_pose prepare_jaw_contact plan_finger_imprint build_clevis_trial build_jaw_finger_trial plan_clevis_design read_clevis_review check_fork_drive |
| 旧供料/接料/交接结构 | 21 | 10983 | trial_bend_guide trial_feed_line trial_feed_joint trial_feed_seat check_guide_travel plan_round_centering plan_buffer_rack plan_pass_guide plan_guided_handoff plan_handoff_assembly prepare_handoff_assembly verify_handoff_assembly compare_transfer_rests plan_indexed_transfer plan_orientation_ports plan_pusher_changeover plan_landing_stand plan_beam_hook check_indexed_hardware design_indexed_mount design_inline_mount |
| 旧横移/直驱缸单元 | 15 | 10857 | prepare_traverse_rail plan_traverse_layout plan_runner_shift plan_installed_cylinder_tools plan_cylinder_tools prepare_cylinder_pose plan_cylinder_poses check_cylinder_poses check_bank_reversal check_bank_stroke check_port_bank plan_port_transfer check_rod_coupling plan_coupled_axis plan_axis_setting |
| 旧试验板（凸台、开关、缓冲止挡、销工装） | 11 | 7245 | plan_tab_gauge plan_switch_plate plan_pin_reset plan_pin_span plan_damper_fit plan_damper_setting plan_stop_window plan_stop_relief compare_pin_stages read_pin_stage build_lead_pin_trial |
| 旧长槽/调节板试件（通用部分并入 slot-adjust） | 12 | 6489 | review_plate_duty plan_plate_fasteners plan_plate_access review_plate_installation design_adjuster_plate trial_slot_inset check_recessed_slot_travel rebuild_recessed_plate design_slot_bridge check_slot_readback design_channel_plate inspect_arc_slots |
| 旧背装/螺钉试件与逐实例螺钉回读 | 16 | 2927 | screen_backed_joint review_backed_joint_loads trial_backed_patterns trial_pin_bracing compare_pin_service trial_captive_pins check_screw_readback check_guide_screws check_screw_routes check_screw_mixups check_screw_substitution plan_screw_seat measure_screw_gauges measure_socket measure_side_locators find_locator_interfaces |
| 旧法兰/套筒/接头构件 | 24 | 4125 | inspect_spanner_flats plan_spanner_sleeve plan_catalog_fastening screen_socket_catalog prepare_catalog_assembly verify_catalog_assembly plan_mate_plate rebuild_stepped_flange design_captive_flange plan_flange_assembly prepare_flange_assembly screen_flange_fasteners check_socket_drive design_hollow_insert plan_insert_cover plan_socket_trial plan_socket_group plan_groove_joint plan_groove_options plan_saddle_joint plan_radial_seat check_port_seat check_ports plan_opposed_ports |
| 旧转台/转盘/随动轴件 | 14 | 3897 | extract_shaft_envelope review_shaft_envelope plan_port_body review_port_body plan_radial_pockets compare_rotary_payloads compare_rotary_groups compare_rotary_options review_pad_support plan_pad_ring inspect_saved_coupler check_pickup_surface check_seated_rotation check_screw_motion |
| 旧钻削工装 | 2 | 1986 | plan_drill_backing plan_drill_route |
| 旧封板/沉孔加宽/尾端铣削件 | 8 | 1943 | plan_panel_ends plan_counterbore_pads plan_seat_tail trial_seat_extension trial_axial_adjustment recheck_placed_solids plan_face_delta plan_mount_shift |
| 旧检修/俯仰/定心/弧槽试件 | 15 | 3264 | plan_pivot_removal revise_pivot_access design_pivot_joint design_arc_mate check_pivot_withdrawal check_pivot_context plan_pitch_design build_link_gauge check_pitch_link check_trunnion plan_drive_project build_drive_project check_face_drive check_register_drive fit_slide_register |
| 旧成形/型管/同族改型试件 | 10 | 1766 | review_return_panel balance_span_pair plan_tube_shift rebuild_tube_member trial_adjuster_relief check_axial_restraint check_panel_insert fit_end_clearance trial_pin_relief trial_native_resize |
| 旧采购图逐项核对（通用对账已在 A） | 6 | 367 | compare_step_plate_pdf review_part_mass review_counterbore_faces review_blind_plate review_member_threads review_step_threads |
| 旧快照装配试建 | 2 | 696 | plan_snapshot_assembly build_snapshot_assembly |

行数按组分别统计，组间有共用模块，不能相加。另外 `cadmcp turned-review` 命令只服务 6 个 C 类工具，一起下线。

## D：拿不准

| 工具 | 疑点 |
|---|---|
| plan_translation_cycle | 多组分段平移干涉是通用问题，但输入绑定完整装配快照和旧试件链；linear-sweep 是否够用待定 |
| plan_rotary_layout | 环形阵列装配通用，但装配 spec 可能已能直接表达 |
| plan_metering | 节流阀与气管口径估算通用，代码绑定直通阀旧布局 |
| plan_flange_plate | 等分孔法兰板很常见，应做成模板还是删 |
| plan_ring_plate | 同上，且被其他模块当公共函数用 |
| plan_round_sleeve | 直套筒/垫片整件核形通用，但与 spacer-select 重叠 |
| build_round_sleeve | 同上，带 SW 2024 试建 |
| plan_edge_stock | 孔边余壁是通用规则，可能应并入出图规则检查 |
| check_bore_growth | 扩孔复核依赖内核，使用场景少 |
| check_round_stock | 棒料/管料工序核对，使用场景少 |
| check_annular_support | 吸盘唇口贴合判定，仅真空场景 |
| compare_pair_regions | 跨工位干涉区比对，core 干涉工具说明指向它 |
| compare_local_axial_overlaps | 解释螺纹/同轴干涉，对豁免审查可能有用 |
| compare_axial_overlaps | 同上 |
| audit_tap_overlaps | 攻丝重叠逐孔解释，对豁免审查可能有用 |
| draft_step_plate | 从 STEP 反画台阶孔板：已有模型出图会用到，但只认特定板型 |
| extract_step_counterbores | 同上（提取台阶孔） |
| check_step_sections | 同上（STEP 与规格核对） |
| check_step_scene | 多件 STEP 装入检查，内容混杂 |
| check_step_plate | STEP 与 SW 零件复核，可能属对账 |
| inspect_fastener_step | 量供应商紧固件 STEP |
| inspect_joint_bores | STEP 孔壁复核 |
| inspect_socket_step | 量内六角螺钉 STEP |
| measure_mounting_seats | STEP 通孔座面识别，geom/features 可能已覆盖 |
| measure_screw_geometry | SW 螺钉回读，只服务实测螺钉链 |
| measure_face_clearance | SW 平面到边界距离回读 |
| compare_configuration_fit | 多构型姿态干涉对照，改版场景可能用到 |
| capture_configuration_fit | 同上（SW 采集） |
| capture_assembly_trial | 装配结构加干涉一次采集，可能属回读平台能力 |
| read_sw_part_bounds | 只支持一个 SW 存档版本 |
| plan_adjuster_travel | 顶丝调节行程通用，但模型绑定锁紧排孔结构 |
| plan_product_family | 多规格产品读工艺并量测，和设计输入读取重叠 |
| check_assembly_support | 自重支承条件审核，依赖学习记录 |

## 专题文档

| 去向 | 文件（行数） |
|---|---|
| 保留（通用工程知识，只删掉指向下线工具的段落） | main-flow(99) design-priorities(73) holes(201) shaft-holes(103) shaft(69) sheet-metal(54) frame(59) gear(13) spline(14) casting(8) drawing(75) precision(58) bom(148) assembly(130) release(9) revision(19) edit-existing(21) archive(11) batch(137) historical-drawings(230) machine-work(56) sleeve(77) |
| 保留并改写（通用部分留下，个案叙述删掉） | plate(501) pneumatic(221) part-comparison(225) design-transfer(205) project-workflow(366) station-plan(1026) slot-adjustment(298) slot-fastening(161) socket-access(103) motion(414) grip-drive(85) assembly-interface-checks(83) |
| 并入知识卡片或 main-flow 后删除原文 | joint-loads(50) joint-preload(27) linear-chain(9) dovetail(8) pneumatic-screen(43) mount-search(112) mounting(14) counterbore-joint(415) edge-stock(51) rotary-drive(44) service-route(57) service-search(19) project(50) round-sleeve(35) |
| 删除 | mount-shift(9) pin-span(30) radial-pockets(28) rotary-options(28) |

并入去向：joint-loads→screw-counterbore；joint-preload→screw-counterbore；counterbore-joint→screw-counterbore；linear-chain→tolerance-fit；dovetail→linear-guide；pneumatic-screen→pneumatic-cylinder；mount-search、mounting→locating-pin；edge-stock→plate-design；rotary-drive→新卡 rotary-drive；service-route、service-search→interference-access；project→main-flow 第 4 步；round-sleeve→support-spacer。
`SKILL.md` 保留，改掉指向已删文件的链接。`data/knowledge/` 现有卡片全部保留。

## 对标准接口的影响

- 删除工具 227 个（D 若下线再加 33 个），名单见 `slim_plan.json` 中类别 B、C、D 的键。它们都不在 `interface_stability.yaml` 的稳定名单里（已核对）。
- 只随这些工具出现的入参模型会从快照里消失。PartSpec、AssemblySpec、DrawingSpec、错误码、能力项不变。
- 要一起改：`tool_profile.py`（DRAWING 名单里的 `cad_screen_pneumatic_duties`，以及核心说明改写里指向 `cad_check_slot_readback`、`cad_screen_joint_preload` 的句子）；
  `cad_calc` 等保留工具说明里提到的下线工具；`design_workflow.py`（activities 取值，里面提到约 178 个下线工具名）；`tests/data/legacy_tool_names.txt`；`docs/WINDOWS_TEST.md`。
- 升一次 `INTERFACE_VERSION` 次版本，`CHANGELOG` 记一节，重新导出。建议最后一批统一做。

## 分批

每批都跑：全模块 `-W error` 导入、`test_generic_tools`、`test_interface`（升版本前预期失败）、`test_learn`、`test_desktop_*`、`test_packaging_*`，再加下表的相关测试。全部完成后跑一次全量。

| 批 | 内容 | 工具 | 相关测试文件（约） |
|---|---|---:|---:|
| 0 | 把个案模块里的公共函数（如 `traverse_trial._walls`、`jaw_contact._difference`/`_patch`）迁到 `geom/` | 0 | 设计流程、checked_build、step_change |
| 1 | B 的 22 个方法登记并补测试（旧工具暂留，结果对照） | 0 | 各方法测试 |
| 2 | 去掉 `turned-review` 命令；删 B 旧工具；C“被现有方法/主流程/模板覆盖”三组 | 45+17 | 25＋B |
| 3 | C：夹爪、供料交接、横移缸单元 | 45 | 85 |
| 4 | C：试验板、长槽、背装螺钉试件 | 39 | 45 |
| 5 | C：法兰套筒、转台、钻削、封板 | 48 | 46 |
| 6 | C：检修俯仰、成形型管、采购图核对、快照 | 33 | 37 |
| 7 | 专题文档改写、接口版本与快照、D 按审定结果处理、全量测试 | D | 全量 |
| 8 | 清理下线后没有入口走到的模块、函数和测试 | 0 | SW、Creo 全部＋引用到改动模块的 |

第 0、1 批已做（未删任何旧工具）：公共内核几何函数在 `geom/brep.py`；21 个新方法在能力库
（`registry/general.py`，新计算在 `mech/`），gripper-retention 并入 `method/gripper-grip`。
删 C 类前仍须处理：D 类保留模块还整段引用着若干 C 类模块的业务函数（如 `post_trial`、`traverse_bridge`、
`handoff_sweep`、`line_plan`），这些不是公共函数，随所在批次按 `module_usage.py` 复核。

每批里不再被任何保留代码引用的模块当批删（用 `scripts/module_usage.py` 复核），测试随模块删。

**状态：第 0～8 批已完成。**现状数字见 `docs/MODULE_AUDIT.md`。
