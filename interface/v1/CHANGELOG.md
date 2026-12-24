# 接口 v1 变更记录

## 1.698.0

- 行为变化（SolidWorks，实验性）：装配件与相邻件贴着的平面用面贴面配合，同轴的孔（或孔与轴）用孔对孔配合，相邻件改尺寸后跟着移动；认不出的方向、子装配和面数过多的件仍用基准面距离配合。构建结果 `regen.mates` 列出只有距离配合的件。
- 修复：AI 原位挪动已有配合的件后，不再因配合重建而误判约束被改。

## 1.697.0

- 行为变化：零件图里主、俯、左等投影视图单独写了不同的 `scale` 时返回 `SPEC_INVALID`；轴测图、展开图和局部放大图不受限。
- 行为变化（SolidWorks，实验性）：装配只固定一个基准件，其余件用三个基准面的重合或距离配合定位，`mode: fixed` 的件也一样；建不成配合的件才固定，并在 `regen.warnings` 里列出。引用 `file:` 原生文件的装配和插座试装不变。

## 1.696.0

- `DrawingSpec` 增加装配图可选字段（实验性）：`acceptance`（整体验收要求）、`place_notes`（指到件上的引线说明）、`bom_remarks`（明细表备注）、`location_dims`（局部安装尺寸）。后三项目前只支持 SolidWorks，其他目标返回 `CAPABILITY_UNSUPPORTED`。
- 行为变化：安装版里两件以上的装配出图不填 `acceptance` 时返回 `SPEC_INVALID`。
- SolidWorks 工程图写自定义属性 `Projection`，并在标题栏旁注明第一角或第三角画法。

## 1.695.0

- `cad_calc` 增加 `kind="part_strength"`（实验性）：登记并计算自制零件的强度，几何取自当前规格；返回 `passed`、`missing`、`show_user`。
- `breakdown.items` 增加 `load`（受力）；安装版新建会话时自制零件必填。增加 `selection`（选型依据）；外购件必填，签审时由工程师确认。
- 行为变化：安装版里自制零件没核算强度或没通过时，签审包记为有问题，`cad_change_commit` 返回 `CHECKS_NOT_PASSED`，`details.strength` 列出原因。

## 1.694.0

- `cad_job_status` 查未完成的任务时最多等 20 秒再返回，减少反复查询。
- 安装版还有自制零件没有零件图时，签审包记为有问题、不能签署。
- `breakdown` 增加必填的 `priorities`（安全、成本、制造、安装四项依据），写进拆解表和审图清单的 `design_review`。
- 规则 R011 增加异形型腔的尖内角（警告）。

## 1.693.0

- `DrawingSpec` 增加可选字段 `assembly_steps`（实验性）：装配步骤，每步 `parts`（顶层实例 ID 或图号）和 `do`。印在装配图技术要求下方，件号取明细表序号。填了以后 `bom_table`、`balloons` 不能关，每个顶层实例都要安排到某一步。
- 填了 `assembly_steps` 的装配图同时印各件安装位置（自总装最左、最前、最低处量起；30 件以内）。
- 零件图：不通的长圆槽标宽度、全长、方向和中心；顶面异形凹槽编号，轮廓点坐标写进技术要求（原来是外框尺寸和“轮廓按模型”）。
- 行为变化：安装版里还有自制零件没有零件图时，`cad_change_commit` 返回 `CHECKS_NOT_PASSED`，`details.missing_part_drawings` 列出缺哪些；`cad_build_drawing` 返回 `show_user`（零件图进度）。
- 行为变化：安装版里两件以上的装配出图不填 `assembly_steps` 时返回 `SPEC_INVALID`，`details.instances` 列出实例。

## 1.692.0

- `cad_change_begin` 增加可选入参 `breakdown`（实验性）：需求、零件表、分步计划和假定值。安装版新建会话必须传，否则返回 `SPEC_INVALID`，不建会话；续版、导入已有文件和接着画时可不传。返回 `show_user`、`breakdown_file`。
- `cad_change_status` 和接着画的返回增加 `breakdown`（各步完成情况）。

## 1.691.0

- `cad_change_begin` 增加可选入参 `existing`（实验性）：`ask`（默认）、`continue`、`new` 或某个 `change_id`。
- 行为变化：同一项目（项目名 + `output_dir`；没传时按 `target`）还有没提交、已有模型的会话时，默认不再新建，返回 `SPEC_INVALID`，`details.unfinished` 列出这些会话。空会话直接用回去。
- `continue` 切回内存里的会话，或在 CadMCP 重启后从磁盘恢复（核对目标和文件 SHA-256，实测值重新回读）；返回增加 `resumed`、`changed_files`。
- `cad_change_status` 没有当前会话但有未完成会话时返回 `change_id: null` 和 `unfinished`，不再报错。
- 接回的会话有被改动文件时，返回里增加 `unresolved_models`、门禁 `resumed_files_resolved`，重建前不能提交。

## 1.690.0

- `cad_change_begin` 返回增加可选的 `naming`（实验性）：用户在“图纸信息”页设置的项目名称、图号格式和文件名规则。设置后，新建的自制零件和装配不符合规则时返回 `SPEC_INVALID`，并给出应有的名字；没设置时行为不变。
- 建好的零件、装配和发布结果附 `thumbnails`；`cad_build_part`、`cad_build_checked`、`cad_build_assembly`、`cad_change_commit`、`cad_job_status` 在 core 目录里只返回文字和图片，不带结构化结果。

## 1.689.0

- `cad_change_begin` 增加可选入参 `output_dir`（实验性）：原生模型和图纸保存到 `<output_dir>/<项目>/模型图纸`，导出到 `导出`，发布到 `<output_dir>/发布/<项目>/<版次>`；已有内容的项目文件夹不使用、改用 `<项目>-2` 等。安装版必须传（续版沿用上一版的目录）。
- `cad_change_begin`、`cad_change_status` 返回增加 `output_dir`、`model_dir`、`export_dir`。
- AI 使用说明增加分步实现要求：拆解表附分步计划，一步一检查。

## 1.688.0

下线 227 个实验性工具（都不在稳定名单里）。旧工具名调用得到 `Unknown tool`；用 `cad_find` 查替代方法，`cad_describe` 看入参，`cad_run` 执行。

### 下线：改用能力库方法

- `method/assembly-order`：`cad_plan_assembly_order`
- `method/bolt-group`：`cad_plan_joint_loads`
- `method/damper-duty`：`cad_screen_damper_duty`
- `method/drill-limits`：`cad_screen_drill_limits`
- `method/fitting-spacing`：`cad_plan_port_spacing`、`cad_plan_port_order`
- `method/gripper-grip`：`cad_screen_grip_drive`
- `method/hole-pattern-pose`：`cad_search_mounting_poses`、`cad_plan_mount_key`、`cad_check_mount_reversal`、`cad_screen_locator_pair`
- `method/jaw-contact`：`cad_compare_jaw_sets`、`cad_design_parallel_jaws`
- `method/linear-sweep`：`cad_plan_linear_clearance`
- `method/option-compare`：`cad_compare_selection`
- `method/rotary-drive`：`cad_plan_rotary_drive`、`cad_plan_index_cycle`、`cad_plan_cam_index`、`cad_prepare_moving_mass`
- `method/rotary-sweep`：`cad_plan_rotary_clearance`、`cad_check_pivot_sweep`
- `method/screw-length`：`cad_plan_counterbore_joint`、`cad_plan_common_screws`、`cad_plan_blind_fastening`、`cad_plan_through_fastening`、`cad_plan_side_fastening`
- `method/service-path`：`cad_plan_service_route`、`cad_search_service_route`
- `method/slide-drive`：`cad_plan_slide_drive`
- `method/slot-adjust`：`cad_plan_slot_joint`、`cad_plan_slot_pattern_motion`、`cad_design_adjustable_plate`
- `method/support-reactions`：`cad_check_support_envelope`、`cad_check_slide_support`
- `method/takt-buffer`：`cad_plan_feed_buffer`、`cad_plan_process_line`
- `method/thread-fit`（`internal_wall` 字段）：`cad_screen_thread_wall`
- `method/tool-access`：`cad_plan_socket_access`、`cad_plan_socket_sweep`、`cad_plan_axial_access`
- `method/transfer-stroke`：`cad_plan_transfer`、`cad_plan_guided_axis`
- `method/variant-supports`：`cad_plan_product_support`、`cad_plan_product_guides`
- `method/wrench-swing`：`cad_plan_hex_key`

### 下线：按组

- 被现有能力库方法覆盖（9）：`cad_plan_station`、`cad_screen_pneumatic_duties`、`cad_plan_spacer`、`cad_plan_linear_chain`、`cad_screen_dovetail`、`cad_screen_joint_preload`、`cad_screen_thread_fit`、`cad_screen_mount_play`、`cad_plan_slot_layout`
- 被主流程覆盖（cad_project_begin/put/check）（5）：`cad_read_station_inputs`、`cad_plan_station_supports`、`cad_compile_drawing_studies`、`cad_compile_project_brief`、`cad_check_process_order`
- 被机构模板覆盖（four-post-support）（3）：`cad_plan_support`、`cad_measure_support`、`cad_check_support`
- 旧夹爪/夹指结构与其试建（9）：`cad_check_jaw_changeover`、`cad_prepare_gripper_pose`、`cad_prepare_jaw_contact`、`cad_plan_finger_imprint`、`cad_build_clevis_trial`、`cad_build_jaw_finger_trial`、`cad_plan_clevis_design`、`cad_read_clevis_review`、`cad_check_fork_drive`
- 旧供料/接料/交接结构（21）：`cad_trial_bend_guide`、`cad_trial_feed_line`、`cad_trial_feed_joint`、`cad_trial_feed_seat`、`cad_check_guide_travel`、`cad_plan_round_centering`、`cad_plan_buffer_rack`、`cad_plan_pass_guide`、`cad_plan_guided_handoff`、`cad_plan_handoff_assembly`、`cad_prepare_handoff_assembly`、`cad_verify_handoff_assembly`、`cad_compare_transfer_rests`、`cad_plan_indexed_transfer`、`cad_plan_orientation_ports`、`cad_plan_pusher_changeover`、`cad_plan_landing_stand`、`cad_plan_beam_hook`、`cad_check_indexed_hardware`、`cad_design_indexed_mount`、`cad_design_inline_mount`
- 旧横移/直驱缸单元（15）：`cad_prepare_traverse_rail`、`cad_plan_traverse_layout`、`cad_plan_runner_shift`、`cad_plan_installed_cylinder_tools`、`cad_plan_cylinder_tools`、`cad_prepare_cylinder_pose`、`cad_plan_cylinder_poses`、`cad_check_cylinder_poses`、`cad_check_bank_reversal`、`cad_check_bank_stroke`、`cad_check_port_bank`、`cad_plan_port_transfer`、`cad_check_rod_coupling`、`cad_plan_coupled_axis`、`cad_plan_axis_setting`
- 旧试验板（凸台、开关、缓冲止挡、销工装）（11）：`cad_plan_tab_gauge`、`cad_plan_switch_plate`、`cad_plan_pin_reset`、`cad_plan_pin_span`、`cad_plan_damper_fit`、`cad_plan_damper_setting`、`cad_plan_stop_window`、`cad_plan_stop_relief`、`cad_compare_pin_stages`、`cad_read_pin_stage`、`cad_build_lead_pin_trial`
- 旧长槽/调节板试件（通用部分并入 slot-adjust）（12）：`cad_review_plate_duty`、`cad_plan_plate_fasteners`、`cad_plan_plate_access`、`cad_review_plate_installation`、`cad_design_adjuster_plate`、`cad_trial_slot_inset`、`cad_check_recessed_slot_travel`、`cad_rebuild_recessed_plate`、`cad_design_slot_bridge`、`cad_check_slot_readback`、`cad_design_channel_plate`、`cad_inspect_arc_slots`
- 旧背装/螺钉试件与逐实例螺钉回读（16）：`cad_screen_backed_joint`、`cad_review_backed_joint_loads`、`cad_trial_backed_patterns`、`cad_trial_pin_bracing`、`cad_compare_pin_service`、`cad_trial_captive_pins`、`cad_check_screw_readback`、`cad_check_guide_screws`、`cad_check_screw_routes`、`cad_check_screw_mixups`、`cad_check_screw_substitution`、`cad_plan_screw_seat`、`cad_measure_screw_gauges`、`cad_measure_socket`、`cad_measure_side_locators`、`cad_find_locator_interfaces`
- 旧法兰/套筒/接头构件（24）：`cad_inspect_spanner_flats`、`cad_plan_spanner_sleeve`、`cad_plan_catalog_fastening`、`cad_screen_socket_catalog`、`cad_prepare_catalog_assembly`、`cad_verify_catalog_assembly`、`cad_plan_mate_plate`、`cad_rebuild_stepped_flange`、`cad_design_captive_flange`、`cad_plan_flange_assembly`、`cad_prepare_flange_assembly`、`cad_screen_flange_fasteners`、`cad_check_socket_drive`、`cad_design_hollow_insert`、`cad_plan_insert_cover`、`cad_plan_socket_trial`、`cad_plan_socket_group`、`cad_plan_groove_joint`、`cad_plan_groove_options`、`cad_plan_saddle_joint`、`cad_plan_radial_seat`、`cad_check_port_seat`、`cad_check_ports`、`cad_plan_opposed_ports`
- 旧转台/转盘/随动轴件（14）：`cad_extract_shaft_envelope`、`cad_review_shaft_envelope`、`cad_plan_port_body`、`cad_review_port_body`、`cad_plan_radial_pockets`、`cad_compare_rotary_payloads`、`cad_compare_rotary_groups`、`cad_compare_rotary_options`、`cad_review_pad_support`、`cad_plan_pad_ring`、`cad_inspect_saved_coupler`、`cad_check_pickup_surface`、`cad_check_seated_rotation`、`cad_check_screw_motion`
- 旧钻削工装（2）：`cad_plan_drill_backing`、`cad_plan_drill_route`
- 旧封板/沉孔加宽/尾端铣削件（8）：`cad_plan_panel_ends`、`cad_plan_counterbore_pads`、`cad_plan_seat_tail`、`cad_trial_seat_extension`、`cad_trial_axial_adjustment`、`cad_recheck_placed_solids`、`cad_plan_face_delta`、`cad_plan_mount_shift`
- 旧检修/俯仰/定心/弧槽试件（15）：`cad_plan_pivot_removal`、`cad_revise_pivot_access`、`cad_design_pivot_joint`、`cad_design_arc_mate`、`cad_check_pivot_withdrawal`、`cad_check_pivot_context`、`cad_plan_pitch_design`、`cad_build_link_gauge`、`cad_check_pitch_link`、`cad_check_trunnion`、`cad_plan_drive_project`、`cad_build_drive_project`、`cad_check_face_drive`、`cad_check_register_drive`、`cad_fit_slide_register`
- 旧成形/型管/同族改型试件（10）：`cad_review_return_panel`、`cad_balance_span_pair`、`cad_plan_tube_shift`、`cad_rebuild_tube_member`、`cad_trial_adjuster_relief`、`cad_check_axial_restraint`、`cad_check_panel_insert`、`cad_fit_end_clearance`、`cad_trial_pin_relief`、`cad_trial_native_resize`
- 旧采购图逐项核对（通用对账已在 A）（6）：`cad_compare_step_plate_pdf`、`cad_review_part_mass`、`cad_review_counterbore_faces`、`cad_review_blind_plate`、`cad_review_member_threads`、`cad_review_step_threads`
- 旧快照装配试建（2）：`cad_plan_snapshot_assembly`、`cad_build_snapshot_assembly`

### 其他变化

- `cadmcp turned-review` 命令下线。
- `cad_plan_workflow`：下线任务从 `activities` 枚举里去掉；推荐里的能力库方法放在新字段 `via_library`，同时建议 `cad_run`。
- `method/gripper-grip` 新增可选入参 `jaw_force_max_N`、`retention`（失压保持校核）。
- 下线工具独用的入参模型从快照中消失。PartSpec、AssemblySpec、DrawingSpec、错误码、能力项不变。

### 新增能力库方法（21）

`method/takt-buffer`、`method/jaw-contact`、`method/linear-sweep`、`method/rotary-sweep`、`method/service-path`、`method/tool-access`、`method/wrench-swing`、`method/screw-length`、`method/bolt-group`、`method/slot-adjust`、`method/hole-pattern-pose`、`method/rotary-drive`、`method/slide-drive`、`method/damper-duty`、`method/support-reactions`、`method/drill-limits`、`method/fitting-spacing`、`method/assembly-order`、`method/option-compare`、`method/transfer-stroke`、`method/variant-supports`

## 1.687.0

- 删除实验性工具 `cad_derive_gusset`（只服务个别结构，不在 core 目录）。
- 运动定义增加回转：`motions[].kind = rotary`，给 `from`（原点和 +Z 定回转轴）和 `angle_deg`，不给 `to`（实验性）。
- 运动定义增加 `rides_on`（实验性）：本运动骑在另一个运动上，位姿、扫掠和整机检查按串联合成；循环和未知引用拒绝。
- 出图检查新增警告 D032：配合代号没有写出极限偏差（含标准表里没有的公差带）。
- `cad_find` 未限定类别时另返回 `library_items`（标准件/外购件库条目），原有字段不变。

## 1.686.0

- 设计项目 `concept` 的 `custom` 增加可选字段（实验性）：`motions`、`action_points`（格式同模板 `module.yaml`，数值须直接给出），
  `calcs`（`name`、`kind`、`inputs`、`criteria`、`material`）。计算由程序执行；几何量用 `{part, path}` 或 `{motion}`
  绑定本机构规格，手填的列为须人确认。
- `serves[].covers` 可对 custom 引用 `derived.<计算名或运动名>.<结果>`、`check.<计算名>.<结果>`。
- 项目检查新增：error `calc_failed`，pending `custom_unchecked`、`calc_geometry_unlinked`，warning `custom_calculation`。
- 逐个工艺量核对：力、扭矩、质量须有不小于它的计算载荷，否则 pending `custom_unchecked` 或 error `calc_load_too_small`；
  `calcs[].share`（分担数，带来源）按 载荷×分担数 比较并须确认（pending `calc_load_shared`）。行程类量大于运动行程报
  error `motion_stroke_too_small`，不能判定是行程的长度量保持 pending。强度类计算缺应力或安全系数判据报 pending
  `calc_strength_missing`。Q235 库内屈服强度按 GB/T 700 厚度分档。
- 不带新字段的旧 custom 行为不变。

## 1.685.0

- 发布清单增加 `foreign_files`（去掉 CAD 版次的小写相对路径）：外来件续版后仍按外来件处理，真实目标上须签署。
- 真实目标上只豁免平台在本次会话写出并登记的规格清单和操作日志；导入的同名文件、旧版次一律须签署。
- 平台写出的规格或日志在会话里被改过时，生成签审包和发布都会拒绝并列出文件名：日志移到 `out/altered-files/` 后重试，
  `*.spec.json` 须重新构建；图纸规格含重复键时拒绝。
- 有未处理干涉或检查报错的结果须列给签署人；外部引用变化单独提示。
- 大装配的 `model.json`、`structure.json` 改写到 `out/`，建模失败的日志移到 `out/failed-logs/`，读操作不再改变待发布内容。

## 1.684.0

- 真实 CAD 目标上，发布内容含原生图纸、导入件、从交付包恢复的件，或原生模型和平台规格清单以外的文件
  （含 STEP、计算书、各类图片和其他 CAD 图纸）时，一律要有效的图纸签署。
- 签署摘要纳入登记模型的 `*.spec.json`；签署后内容变化的确认条目须重新逐条确认，并标“自上次签署后有变化”。
  升级前的签署须重签。
- `change_note` 只属于写它的那次修改，不带到下一版。
- 导入装配复查报错且模型没变时，保留此前查出的干涉，未处理的仍挡发布；记录增加 `error`。
- 空的策略文件报明确错误，服务不启动。
- 图框与标题栏版式改由本机 `<learn_dir>/title_blocks.yaml` 配置，内置只有虚构示例；未配置时真实图框报无法识别。

## 1.683.0

- `cad_prepare_review` 增加可选入参 `change_note`：纳入签署内容，签署后才印到图纸更改记录；签审包增加
  `change_note`、`files`、`imported`、`external`。
- `cad_change_begin` 的 `sources` 拒收工作区内的文件；带设计项目标记的发布版本可导入查看，不能再发布。
- `cad_change_commit`：真实目标上含图纸类文件或导入原生件的发布一律要签署；发布内容与签署清单不一致时拒绝；
  引用其他会话的文件时拒绝。`drawing_signoff.signatures[]` 增加 `change_note`。
- 干涉记录增加 `ignored`（不超过 0.001 mm³ 的项数和最大体积）；导入的装配也进干涉门，检查报错记为未检查并须签署。
- 模型、图纸和另存名称拒绝临时文件样式的名字（`~`、`.` 开头，`.tmp`、`.bak`、`.lck` 等结尾）。
- `opposed_flats` 增加可选字段 `side`。
- 部分工具说明的示例数值更换，入参不变。

## 1.682.0

- `cad_find`、`cad_describe`、`cad_read`、`cad_run` 登记为稳定（只冻结入参，能力库条目不在内）；工具和入参无增删。
- 真实 CAD 目标上带图纸的发布一律要有效的图纸签署。策略项增加 `require_drawing_signature`、`disable_interference_gate`；
  `commit_requires` 漏列 `interference_clear` 时自动补上。
- 干涉状态增加 `placeholders`（含包络占位件，须签署）。
- 图纸更改记录的 `by` 只写签署人，没有签署时为空；`description` 改为平台生成。调用方的说明只进 `unsigned_description`。
- `release_warnings` 增加策略提示和“干涉门已关闭仍发布”。
- 停止服务后，还没开始的调用返回 `TARGET_UNAVAILABLE`“服务已停止”。

## 1.681.0

产品几何引用、工艺能力核对、发布前把关。涉及的工具和字段都是实验性。

- `cad_project_get` 的 `part` 支持查询产品的面和孔（如 `inputs/F1/holes?d=8~9&page=1`），默认只给摘要。
- 布置对象：基准增加 `face`、`hole`、`x_to`，`origin_mm`、`normal`、`x_dir` 改为可选；目标增加 `feature`、`pin_d_mm`，
  `point_mm`、`direction` 改为可选。引用编号时由程序算坐标，填写值不符报错；检查结果增加 `machine.datums`。
- 需求、工位、方案对象：增加 `acceptance[].limit`/`op`、`processes[].parallel`、`stations.transfer`/`buffer`、`serves[].covers`。
- `cad_project_begin` 可读 `.xls`，并指出未读图片的位置。
- `cad_check_interference` 增加入参 `exemptions`，返回增加 `release_record`；门禁项增加 `interference_clear`（默认要求）。
- `cad_prepare_review` 返回增加 `signoff`；`cad_change_commit` 返回增加 `drawing_signoff`、`interference`、
  `unsigned_description`、`release_warnings`。设计项目发布须三道门都已由人签署；签署仍没有 MCP 或 REST 入口。
- `cad_plan_workflow` 在精简目录里只推荐可用的工具，返回增加 `via_library`、`full_only`、`note`。

## 1.680.0

稳定性登记与分级门禁。工具、入参、spec 字段、错误码、能力项都没有增删。

- `describe()` / `cad_get_interface` 增加顶层 `stability` 段（默认 `experimental`、说明、稳定元素列表），
  每个工具条目增加 `stability: stable|experimental`；OpenAPI 每个操作增加 `x-stability`。
- 初始稳定集：平台约定 `envelope`、`units`、`errors`、`rest`，以及不碰适配器的 10 个工具
  （`cad_get_interface`、`cad_get_workflow`、`cad_list_targets`、`cad_select_target`、`cad_get_capabilities`、
  `cad_search_library`、`cad_job_status`、`cad_job_cancel`、`cad_get_conventions`、`cad_find_similar`）。
- `cad_calc` 暂不登记稳定：它还带着只服务个别结构的计算种类，迁出后再升。
- 其余全部工具、spec 和模型字段、能力项、适配器 SDK 方法为实验性（还没有真机证据）。
- 门禁只对稳定元素报不兼容；稳定元素降回实验性算不兼容；升稳定要有 `interface/v1/evidence/` 里的真机证据。
- 1.679.0 → 1.680.0 把未验证部分划为实验性是一次性重新分类，不算降级。
- 门禁比对补全：联合的具名分支按 `$defs` 名配对，元组各项、字典取值类型、单位和返回信封纳入比对；
  名叫 `title` / `description` 的字段和入参被改、删也算内容有变；只升修订号不能导出。

## 1.679.0

实验性新增，入参和返回字段仍可能调整。

通用工具与 core 目录：

- `cad_find`、`cad_describe`、`cad_run`、`cad_apply`、`cad_read`：检索和执行能力库条目。
- `cadmcp serve --tool-profile core`：通用工具加常用建模、出图、审图工具的精简目录，支持 stdio 和 HTTP。
  原有工具不改名、不改参数、不删除；core 目录里部分工具的说明文字另写，只提 core 内可用的做法。

设计项目：

- `cad_project_begin`、`cad_project_get`、`cad_project_put`、`cad_project_check`、`cad_project_expand`，已加入 core 目录。
- `cad_project_begin` 读 STEP 包络和 Excel 工艺表（.xlsx/.xlsm）；旧 .xls 记为未读取。
- `cad_project_put` 的 `kind`：requirements、stations、concept、layout。
- `cad_project_get` 的 `part` 另支持 `inputs/F<n>[/<段号>]`（工艺表明细）和 `findings/<代码>`（某类异常的全部条目）。
- `cad_project_check` 核对标为客户给定的数值与所引单元格或原文；有布置时做位姿求解、螺纹孔、安装孔和整机包络检查，
  返回 `suggestions`、`machine`、`to_confirm`。同一代码超过 20 条时折叠。
- `cad_project_expand` 返回步骤、接口坐标系、作用点、运动和各状态位姿；有布置时追加总装配和总装图。
  会在项目目录写 `issued.json`，因此是写入类工具，REST 只能 POST。
- 能力库条目 `data/design-requirements`、`data/design-stations`、`data/design-concept`、`data/design-layout`。
- 命令行 `cadmcp design approve|status`。审批没有 MCP 或 REST 入口；未决项须逐条确认并写理由。

已有工具的行为调整（入参不变）：

- `cad_build_checked`：试算规格，以及改过规格、删过试算标记或签署已失效的设计项目规格会被拒绝。
- `cad_change_commit`：拒绝含试算件或签署已失效的设计项目零件。
- 库检索：示例件（`CYL-SC*`、`SRV-*`）标 `status: example` 并排在最后，计算工具不再推荐。
  规格引用示例件时给出警告 R020（零件）、A013（装配）。

标准数据：

- 内六角螺钉沉孔改按 GB/T 152.3-1988：M3 6×3.4、M4 8×4.6、M5 10×5.7、M6 11×6.8、M8 15×9、M10 18×11（M12 以上不变）。
  图纸沉孔标注和余壁校核随之改变。
- 细牙底孔增加 M10×1.25、M12×1.25、M16×1.5。
- 标准件库增加 ISO 15552 气缸 20 种、细牙薄螺母 3 种、内六角螺钉 M5–M12 常用长度 64 种。

分发调整：

- 项目专用内容改由单独安装的项目包提供，通用目录不含项目专用工具。
- `cadmcp serve --project-pack <名称>`：core 目录下挂载项目包的能力库条目和专题。
