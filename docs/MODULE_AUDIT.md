# 模块盘点

重跑：`python scripts/module_usage.py`（约半分钟，纯静态分析，不需要 CAD）。
`--list full|tests|unused|import-only` 列模块（行数、名字、谁 import），`--why cadmcp.<模块>` 看单个模块，`--json` 导出全部
（每个模块的行数、入口、import 者、是否只测试用、归 core 还是 full、是否个案候选）。

## 判定口径

- 入口：cli、desktop、gateway、registry（能力库方法）、模板 sizing.py、适配器、sdk、scripts（含技能脚本）、packaging、带 `__main__` 的模块。
- 能否删看**模块级** import 链；core / full 归属看**符号级**引用（从工具函数走到具体函数）。
- 个案候选 = 只有 full 目录工具走得到。这是启发式，里面也有通用能力（校验、导出等），删前要逐个看。
- 按方法名过近似，所以 core 偏多、full-only 偏少；适配器内经 `adapter.x()` 调用的模块可能显示为“只有 import”。

## 基线（精简前）

| 项 | 模块 | 行 |
|---|---:|---:|
| 合计 | 1193 | 268363 |
| core 路径用到 | 559 | 163652 |
| 只有 full 目录用到 | 613 | 102187 |
| 只有测试用到 | 9 | 1163 |
| 谁都没用到（含 6 个 FreeCAD 进程内脚本，按裸名互相 import，实际在用） | 7 | 880 |

顶层 547 个模块 109475 行，其中 full-only 64461 行；learn/ 316 个 51767 行，其中 full-only 31224 行。
full-only 按文件名前缀最多的是 row、jaw、drill、socket、pickup、traverse、indexed、slot、pin、port。

## 现状（旧工具下线后）

227 个专用工具已下线。full 目录 149 个工具（脚本输出的“全部 139”只数 `server.py`，另有 10 个通用和设计工具），core 40 个。

| 项 | 模块 | 行 |
|---|---:|---:|
| 合计 | 855 | 209570 |
| core 路径用到 | 485 | 145509 |
| 只有 full 目录用到 | 177 | 30327 |
| 只有 import、没有入口函数走到 | 193 | 33734 |
| 只有测试用到 | 3 | 386 |
| 谁都没用到 | 6 | 843 |

“只有测试用到”的是 `learn/dwg.py`、`gateway/project_retention.py`、`virtual_sharp.py`（原因见下表）。“谁都没用到”的 6 个是 FreeCAD 进程内脚本，按裸名互相 import，实际在用。

## 下线后只剩 import、没有入口走到（只列出，未删）

下面 156 个模块原来由 full 目录工具走到，现在只因被别的模块 import 而保留。静态分析按方法名过近似，删前要逐个确认有没有经 `adapter.x()` 之类的间接调用。

- adapters.solidworks（5）：`cylinder_poses`、`gauge_measurement`、`jaw_poses`、`rail_crop`、`socket_measurement`
- catalogs（2）：`rail`、`socket`
- gateway（3）：`drive_summary`、`link_gauge`、`sw_trial_pair`
- learn（45）：`channel_guide_fit`、`counterbore_plate`、`drive_overlap`、`drive_project`、`face_drive`、`face_drive_slot`、`fitting_index`、`guide_correction`、`guide_fit`、`guide_motion`、`guide_pose`、`guide_retainer`、`guide_support`、`jaw_readback`、`key_export`、`link_anchor`、`orientation_ports`、`paired_span`、`pitch_design`、`pitch_link`、`placed_pair`、`port_tap`、`product_guides`、`rail_overlap`、`recessed_plate`、`register_drive`、`register_tip`、`rest_clamp`、`rest_direction`、`rest_slide`、`rest_travel`、`return_panel`、`scene_extension`、`seat_rework`、`seated_rotation`、`service_delta`、`service_routes`、`slide_fixings`、`slide_register`、`tool_neighbors`、`trial_flange_pin`、`trial_pin`、`trial_plate`、`trunnion`、`trunnion_slots`
- 顶层（101）：`adjustable_plate`、`arm_flexure`、`axial_neighbors`、`axis_trial`、`bank_trace`、`blind_fastening`、`bridge_fastening`、`bridge_loads`、`bridge_stock`、`carrier_translation`、`channel_network`、`contact_passages`、`cylinder_poses`、`drive_project`、`face_drive`、`feed_buffer`、`gauge_readback`、`grip_loss`、`grip_stop`、`guide_substitution`、`handling_case`、`handoff_sweep`、`hex_key`、`jaw_bridge`、`jaw_land`、`jaw_load`、`jaw_motion`、`jaw_route`、`landing_stand`、`line_plan`、`link_gauge`、`locator_discovery`、`locator_envelope`、`locator_paths`、`opposed_pilots`、`pad_pressure`、`pad_ring`、`paired_span`、`pitch_design`、`pitch_link`、`pivot_sweep`、`port_depth`、`port_flat`、`port_installation`、`port_seat`、`post_preload`、`post_screws`、`post_trial`、`probe_seating`、`product_row`、`project_brief`、`radial_guide`、`rail_loads`、`rail_mount`、`rail_overlap`、`rail_parking`、`rail_translation`、`receiver_bank`、`receiver_bridge`、`receiver_cycle`、`receiver_moments`、`register_drive`、`return_panel`、`riser_stack`、`rod_setting`、`row_contact_panel`、`row_drive`、`row_footprint`、`row_handoff`、`row_holding`、`row_lift`、`row_moment`、`row_pad`、`row_payload`、`row_probe`、`row_registration`、`row_rest`、`row_transfer`、`row_traverse`、`screw_supply`、`shared_stage`、`slide_register`、`slide_support`、`slot_bridge`、`slot_joint`、`socket_cap_fit`、`socket_measurement`、`socket_sweep`、`socket_trial`、`station_allocation`、`station_support`、`support`、`support_measurement`、`timed_cylinder`、`transfer`、`traverse_bridge`、`traverse_guide`、`traverse_layout`、`traverse_options`、`tray_mount`、`trunnion`

## 拿不准、没有删

| 项 | 原因 |
|---|---|
| `learn/dwg.py` | 只有测试调用，但 `learn/store.py` 消费它产出的 `dwg_drawing` 记录，技能文档提到 DWG 导入 |
| `virtual_sharp.py` | 技能文档要求直接调用（改写后复核） |
| `cad_compare_pair_regions` | core 目录的 `cad_check_interference` 说明指向它 |
| `gateway/project_retention.py`（68） | 代码里没有调用者，但 `docs/WINDOWS_TEST.md` 写明由本机控制器手动调用 |
| `cad_move_plate_holes`、`cad_doc_structure`、`cad_export_release`、`cad_get_interface`、`cad_select_target` | 技能文档没提，但是通用能力 |
| `adapters/freecad/*` | 适配器冻结且 STEP 复核在用；脚本按裸名互相 import，静态分析看不见 |
| 顶层约 530 个模块的进一步分包 | 改动面大，会和并行改动冲突 |
