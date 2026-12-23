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

## 现状（下线工具和遗留模块清理后）

227 个专用工具已下线，下线后没有入口走到的模块、函数和对应测试也已删除。full 目录 149 个工具（脚本输出的“全部 139”只数 `server.py`，另有 10 个通用和设计工具），core 40 个。

| 项 | 模块 | 行 |
|---|---:|---:|
| 合计 | 669 | 167964 |
| core 路径用到 | 485 | 141634 |
| 只有 full 目录用到 | 158 | 23191 |
| 只有 import、没有入口函数走到 | 26 | 3139 |
| 只有测试用到 | 3 | 386 |
| 谁都没用到 | 6 | 843 |

“只有测试用到”的是 `learn/dwg.py`、`gateway/project_retention.py`、`virtual_sharp.py`（原因见下表）。“谁都没用到”的 6 个是 FreeCAD 进程内脚本，按裸名互相 import，实际在用。

## 只有 import、没有入口函数走到（26 个，保留）

`adapters.freecad.assembly`、`adapters.freecad.document`、`adapters.freecad.export_gui`、`adapters.freecad.step_shapes`、`adapters.freecad.techdraw`、`adapters.freecad.techdraw_assembly`、`adapters.solidworks.bend_arc`、`adapters.solidworks.bend_review`、`desktop.__main__`、`gateway.project_retention`、`learn.counterbore_plate`、`learn.dwg`、`learn.recessed_plate`、`learn.recessed_slots`、`learn.return_panel`、`learn.slot_bridge`、`learn.trial_flange_pin`、`learn.trial_pin`、`learn.trial_plate`、`port_order`、`project_brief`、`return_panel`、`seated_insert`、`slot_joint`、`support`、`virtual_sharp`。

原因：FreeCAD 进程内脚本（适配器冻结）、`scripts/win` 的实机脚本用到、下线之前就只由测试或人直接调用的函数、被保留代码引用数据模型。

清理时保留、以后可再看的：

- 下线之前就没有入口走到的约 40 个函数（如 `learn/sw_saved_index`、`learn/production_titles` 的回读函数，`parallel.private_worker`），不属于本次下线范围。
- `process_diagram.py` 的流程框图解析：原入口工具已下线，只剩 `station_input.read_slides(..., diagram)`，是读工艺流程可复用的能力，保留并改为直接测试它。
- `learn/trial_pin.pin_use`、`learn/trial_flange_pin.flange_pin_use`：生成试件任务，对应的导出和 SW 出图仍在用。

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
