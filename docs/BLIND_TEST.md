# 真实项目盲测

只给 AI 产品 STEP 和工艺表，让它走完整流程出设计；设计锁定后再和工程师原来的设计对比，
统计“能直接用 / 要修改 / 做不了”各占多少，以及下一步该补什么。脚本是 `scripts/blind_test.py`。

**盲测产生的所有文件（含报告）只留在本机，不得放进任何代码仓库。** 脚本拒绝把盲测目录建在 git 工作区里。

## 准备前

- 选一个**没有用来“学习现有项目”**的项目。学过的项目，答案已经在模板库里，盲测无效。
- 盲测用一份单独的节点配置：新的空工作区（设计项目和 learned 目录都在工作区旁边，不会带进旧内容），
  `read_allow` 只放盲测目录里的 `ai_inputs`。工作区和盲测目录不要互相包含。

## 1. 写清单

在项目资料文件夹里建 `blind.yaml`。下面是虚构例子：

```yaml
inputs:                      # 给 AI 的，只能这两类；文件名逐个写全，不能用 *
  product: [产品.step]        # .step / .stp
  process: [工艺表.xlsx]      # .xlsx .xlsm .xls .pptx .txt .md
answers:                     # 封存的答案；可以用 *
  drawings: [图纸/*.pdf]
  models: [模型/*.step]        # 有总装 STEP 时放这里，用来比整机外形
  bom: [BOM.xlsx]             # .xlsx .xls .csv
  summary: [方案摘要.yaml]     # 强烈建议写，见下
  other: [计算书.docx]
```

清单没列到的文件一律封存。脚本不会自己猜哪个是输入。

`方案摘要.yaml` 由工程师按原设计填写（都可省，省掉的项程序判不了）：

```yaml
mechanisms:                        # 原设计有哪些机构
  - {name: 定位座, type: 定位, count: 1, processes: [10]}
  - {name: 压紧机构, type: 夹紧, count: 2, processes: [20]}
processes: [10, 20, 30]            # 设备实际要做的工序号
outline_mm: [600, 400, 500]        # 整机外形
key_dimensions:
  - {name: 工作台面高度, value_mm: 850}
drawings: 12                       # 图纸总张数
hours: 40                          # 原设计花了多少人工小时
```

BOM 表须有一行表头含“名称”和“数量”（或“总数”），最好还有“规格”“属性”（自制 / 外购 / 标准件）。
多张工作表时只读名称带“汇总”的那张，没有就读第一张带表头的。按名称、规格、数量配对，不看图号。

## 2. 分开输入和答案

```powershell
uv run python scripts\blind_test.py prepare D:\blind-source\示例项目 --output D:\blind-run\001 --node-config D:\blind-node\node.yaml
```

- `ai_inputs\`：给 AI 的文件副本。
- `sealed.json`：封存文件的名字、大小、哈希。内容在解封前不读（只算哈希）。
- 脚本检查输入里有没有带进答案的迹象：Excel / PPT 里嵌的图片、附件、批注、隐藏表和隐藏行列、外部链接，
  文字里提到封存文件名，和封存文件内容相同，STEP 里混有多个零件。
  **逐项打开原文件核对**，没有问题输入 `y`；有问题就清理输入，换一个 `--output` 重新 prepare。
  当时没确认的，之后用 `confirm <盲测目录>`。检查只能发现一部分迹象，工艺表里直接写明结构方案之类的，要人看。

## 3. 让 AI 设计

- 节点配置的 `read_allow` 指向 `D:\blind-run\001\ai_inputs`，重启服务。
- **新开一个对话**，只接 CadMCP。AI 客户端自带的读文件、终端、联网等工具要关掉：
  脚本只能管住 CadMCP 服务能读什么，管不住客户端的其他工具。项目名、对话内容里也不要透露原设计。
- 直接用 `ai_inputs` 里的原路径做输入，不要复制到别处（锁定时会核对）。
- 按正常流程做到发布。审批照常由工程师签，但只按输入和常识判断，**不要拿原设计来提示 AI**；
  做审批的人最好不是原设计人。发布时让 AI 一并导出总装 STEP，外形才能自动比。
- 记下 AI 用时和人工审批、操作用时。
- AI 做不下去也算结果：直接用现有的设计项目锁定。

## 4. 锁定

```powershell
uv run python scripts\blind_test.py lock D:\blind-run\001 --design <工作区旁的 design\项目名> --release <发布归档目录> --ai-hours 3 --human-hours 1.5
```

AI 没做到发布就不给 `--release`。发布目录里没有明细表时可用 `--ai-bom` 另给一份。
锁定记录设计项目和发布目录里每个文件的哈希，只能锁一次；之后任何改动都会被 score、report 报出来。
所以要改图做验证，**先复制一份再改**。

## 5. 解封对比

```powershell
uv run python scripts\blind_test.py score D:\blind-run\001
```

生成 `score\评分表.csv`（用 Excel 打开）。每行一项：工序覆盖、机构、BOM（自制 / 外购 / 标准件）、尺寸、图纸。
“程序初判”只有 一致 / 有差异 / 无法自动判断，**只是线索**：一致不代表能用，有差异也不代表错（AI 可能换了一种可行做法）。

工程师逐行填：

| 列 | 填什么 |
|---|---|
| 评定 | 能直接用 / 要修改 / 做不了 |
| 原因分类（后两种必填） | 缺模板、缺外购件、尺寸错、强度没校核、图面问题、输入不足、方案不合理、其他 |
| 修改工时h | 改到能用要几小时；做不了的填自己重做要几小时 |
| 备注 | 具体缺什么（缺哪种模板、哪个型号类别），这是下一步补齐的依据 |

程序没列到的问题（例如 AI 漏掉的功能、强度没校核）在表尾加行，“类别”“项目”要填。不适用的行可以删，报告会注明删了几项。
另存为 CSV 或 xlsx 都可以（xlsx 用 `report --sheet 文件` 指定）。

## 6. 出报告

```powershell
uv run python scripts\blind_test.py report D:\blind-run\001
```

得到 `report.md` 和 `report.json`：三类占比（总的和分类别）、按项数排序的缺口清单、AI 与人工用时。
占比按项数计，不按工作量加权；有未评项时报告标明“结果不完整”。
对外交流结果时只摘原因分类和比例，不要带项目名、零件名、尺寸。
