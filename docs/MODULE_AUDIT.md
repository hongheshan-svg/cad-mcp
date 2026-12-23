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

full 目录 367 个工具里，core 之外的 327 个有 319 个写在技能专题文档（`skills/mechanical-drawing/references/`）里。
如果只认 `SKILL.md` 和 `main-flow.md`（只提到 14 个 core 外工具），另有约 585 个模块、9.7 万行只靠专题文档挂着。
删这一批等于下线对应专题和工具，需要用户决定，本次没有动。
