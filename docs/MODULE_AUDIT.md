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

## 为什么大头还不能删

full 目录基线 377 个工具里，core 之外的 337 个有 329 个写在技能专题文档（`skills/mechanical-drawing/references/`）里。
如果只认 `SKILL.md` 和 `main-flow.md`（只提到 14 个 core 外工具），另有约 585 个模块、9.7 万行只靠专题文档挂着。
删这一批等于下线对应专题和工具。分类和实际可删量见 `docs/SLIM_PLAN.md`（9.7 万行里含平台能力，可删的少于这个数）。

## 精简结果

现在 1187 个模块 267327 行（基线 1193 / 268363），full 目录 376 个工具（脚本输出的“全部 366”只数 `server.py`，不含另外注册的 10 个通用和设计工具）。

- 删除：`adapters/solidworks/body_clearance`、`adapters/solidworks/survey_mirror`、`interference_policy`、`relief`、
  `learn/sleeve_occurrences`、`learn/assembly_recovery`、`learn/head_seat`，以及工具 `cad_derive_gusset`（含 `gusset.py`、服务方法）。
- 迁移：STEP 文本扫描 `learn/offline.read_step` → `geom/step_text.py`；五个 `*_catalog.py` → `catalogs/`。

## 拿不准、没有删

| 项 | 原因 |
|---|---|
| `learn/dwg.py`（268 行） | 只有测试调用，但 `learn/store.py` 消费它产出的 `dwg_drawing` 记录，技能文档提到 DWG 导入 |
| `gateway/project_retention.py`（68） | 代码里没有调用者，但 `docs/WINDOWS_TEST.md` 写明由本机控制器手动调用 |
| `virtual_sharp.py`（50） | 技能文档 `bom.md` 要求直接调用 |
| `cad_build_lead_pin_trial` | 个案试建，技能文档没提；但 `clevis_design` 的结果指向它，`WINDOWS_TEST.md` 有步骤 |
| `cad_compare_pair_regions` | core 目录的 `cad_check_interference` 说明指向它 |
| `cad_move_plate_holes`、`cad_doc_structure`、`cad_export_release`、`cad_get_interface`、`cad_select_target` | 技能文档没提，但是通用能力 |
| `adapters/freecad/*` | 适配器冻结且 STEP 复核在用；脚本按裸名互相 import，静态分析看不见 |
| 顶层约 530 个模块的进一步分包 | 改动面大，会和并行改动冲突 |
