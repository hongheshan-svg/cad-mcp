# CAD-MCP 标准接口 v1

CAD-MCP 对外提供一套与具体 CAD 无关的标准接口：同一组工具、同一份设计规格（spec）、同一套错误码，
后端可以是 SolidWorks、Creo、Inventor、NX、Solid Edge、CATIA、FreeCAD 或 SolveSpace。

## 稳定性与版本

接口元素分**稳定**和**实验性**两档。登记表是 `src/cadmcp/data/interface_stability.yaml`，**不在表里的一律实验性**。
`cad_get_interface` 和 `interface.json` 的 `stability` 段列出稳定元素，每个工具带 `stability` 字段（OpenAPI 里是 `x-stability`）。
当前版本号以 `interface.py` 的 `INTERFACE_VERSION` 和快照的 `version` 为准。

- **稳定**：同一主版本内只加不删。不能删工具、入参、字段、错误码、能力项、枚举值，不能改类型、把可选改必填、
  把只读改成写；稳定元素降回实验性也算不兼容。
- **实验性**：可以改、可以删，但内容变了要升**次**版本并在 `interface/v1/CHANGELOG.md` 加一节，删掉的工具和字段要写明。
- **升稳定**：不碰适配器的平台约定（信封、单位、错误码、REST 绑定）和列在 `tripwire` 里的工具，过绊线测试即可；
  其余一律要 SolidWorks 或 Creo 真机证据（格式见 `interface/v1/evidence/README.md`），没有就导不出快照、测试也报错。
- 目前稳定的：四项平台约定和 14 个不碰适配器的工具（含能力库的 `cad_find`、`cad_describe`、`cad_read`、`cad_run`）。
  全部 spec 字段、能力项和适配器 SDK 都是实验性。
- 稳定只冻结工具的入参。能力库里的条目、方法及其输入 schema 不在接口快照里，可以增删改。

“不碰 CAD 的平台工具只加不删”指登记表里的稳定工具。下面这些同样不碰适配器或属于主流程，但**说明为实验性**：

| 工具 | 为什么还是实验性 | 转稳定条件 |
| --- | --- | --- |
| `cad_project_begin/get/put/check/expand` | 设计项目的对象、字段和 `part` 写法还在调整（1.681.0 刚加产品几何引用） | 连续两个次版本入参不变，且按安装版用真实产品走通一遍全流程；过绊线测试即可，不需要真机证据 |
| `cad_plan_workflow` | `activities` 枚举里有只服务个别结构的取值 | 这些取值迁出后，过绊线测试 |
| `cad_calc` | `kind` 里有只服务个别结构的算法 | 这些算法迁出后，过绊线测试 |
| `cad_apply` | 执行写工作区或驱动 CAD 的方法，算触碰 CAD | SolidWorks 或 Creo 真机证据 |

其余只服务个别结构的计算和规划工具不算平台工具，保持实验性，以便迁到项目包。

元素写法见登记表开头的注释。注意 `tool:<名>` 一旦稳定，它入参里的整棵结构都冻结（例如 `tool:cad_build_part`
会冻结 `spec` 里的全部嵌套字段）。
门禁不比较数值范围、长度、正则等约束的收紧，返回模型字段的类型变化，以及说明文字的语义变化，这些靠评审。

### 改了接口以后怎样重新导出

只改说明文字也会让快照过期：版本号不用升，直接做第 3 步。内容有变按全部步骤做。
几个分支并行时，各分支不升版本、不导出，合并到一起后由一个人做一次。

1. `src/cadmcp/interface.py` 的 `INTERFACE_VERSION` 升次版本（如 1.680.0 → 1.681.0）。
2. 在 `interface/v1/CHANGELOG.md` 顶部加 `## <版本号>` 一节，写清新增、修改、删除了什么。
3. 在没有安装项目包（入口组 `cadmcp.projects`）的环境里运行 `uv run cadmcp interface export`
   （等价于 `python -m cadmcp.cli interface export`）。不要手改或删除快照。
4. `uv run pytest -q tests/test_interface.py tests/test_rest.py`，提交 `interface/`。

## v1.679 设计项目（实验性）

主流程对象：inputs（产品、工艺文件）→ requirements → stations → concept → 规格包。AI 提判断，代码检查和展开，
工程师署名审批。目录默认在工作区旁的 `design/`（`node.yaml` 的 `design_dir` 可改），原子写入，`history/` 保留各版本。
上游对象或输入文件变化后，下游标记过期。

Excel 工艺表（.xlsx/.xlsm/.xls）的锚点为 `F<n>#<工作表名>!<单元格>`，明细用 `part="inputs/F<n>/<段号>"` 分段读取。
候选工序行只是识别结果，不代表工序结论，行顺序也不代表前置关系。

| 工具 | 用途 |
| --- | --- |
| `cad_project_begin(project, files)` | 建项目，读 STEP、Excel、PPTX、文本、Markdown；读不了的记“未读取”。重名时仅当原来那组文件内容变化才重新读取。 |
| `cad_project_get(project, part)` | 阶段、待办、过期、审批状态、推荐条目；`part` 取对象全文。 |
| `cad_project_put(project, kind, value, base_digest)` | 提交 requirements / stations / concept / layout；更新须带当前 `base_digest`。字段见 `data/design-<kind>`。 |
| `cad_project_check(project)` | 分级 findings（error、warning、pending）和异常清单。 |
| `cad_project_expand(project, instance, trial)` | 生成可交 `cad_build_checked` 的 `requests`（先 `cad_change_begin`）；写入类（记录 `issued.json`），REST 只能 POST。concept 门无效时拒绝；`trial=true` 的图纸标“试算，未经审批”。 |

审批只能在命令行完成：`cadmcp design approve <项目> <requirements|concept|drawings> --by <姓名>`，须在交互终端输入确认码，
没有跳过参数；`cadmcp design status <项目>` 查看状态。签署绑定对象摘要和展开结果摘要，任何一项变化即失效。
有错误、过期或未决项时拒绝签署。`drawings` 门尚未支持（无法把审图清单与展开结果可靠对应），一律拒绝。

**这不是安全边界。** 能操作同一账户终端和文件的人或程序（包括带终端权限的 AI 代理）在技术上可以伪造终端或直接改项目文件。
审批记录用于明确责任和发现过期，不用于防恶意篡改。

没有 layout 时不检查总装：机构与产品基准位姿、总装位姿与干涉、禁区、工艺量与机构能力对照、运动时序与可达性、
验收项对应均以 pending 列出。节拍按工位内工序串行求和。

### 整机布置 layout

`cad_project_put(kind="layout")` 给出接地面、接口配对（偏移、间隙、转角）、产品 STEP 与基准、工位摆放、运动状态、
目标点、禁区、取放方向和流向。长度 mm、角度度。

- 检查：求各状态位姿（闭环残差）、声明的螺纹连接、两侧安装孔同轴与规格（0.01 mm）、跨机构包络、相邻状态扫掠、
  禁区、产品取放、作用点、工位流向。结论只凭包络：重叠是“未决”，只有实心长方体才判实体干涉。
- 产品包络以 STEP 读取事实为准（`bbox_min_mm`、`bbox_max_mm`）；布置里填的不符报 error。
- 螺纹连接：两端接口声明同一 `thread`（气缸杆端取库件登记的杆螺纹）、同轴、对端组件不越过杆肩时，这一对包络
  重叠单列为预期，不算分离；旋合长度不在本检查内。
- `suggestions` 给出底板 `holes` 应填的值，不自动改方案。
- 签署：布置并入 concept 门，绑定布置、总装规格和检查报告摘要。
- 展开：全部机构之后追加总装配（各机构装配按第一个状态固定位姿）和总装图；位姿未解出或布置检查有 error 时不出，
  `machine.reason` 写明原因。产品不进总装和明细。
- 仍不检查：实体级干涉、动作时序（扫掠只查状态列表相邻两项）、多个产品之间、人机安全、手和夹爪空间、管线、
  公差累积、刚度、螺钉工具空间、机构间连接螺钉及其明细、工艺量与机构能力对照、验收项对应。取放检查对所有状态都做。

## 项目包（单独安装）

项目专用内容不随通用 MCP 发布，做成单独的分发包，用 entry point 组 `cadmcp.projects` 声明 `ProjectPack`。
full 和 drawing 默认挂载全部已安装包，core 默认一个不挂，用 `cadmcp serve --project-pack <项目名>`（可重复）挂载。

## v1.679 通用工具与 core 目录

专用能力登记到能力库（`src/cadmcp/registry/`），不再为单个案例新增 MCP 工具。`cad_find`、`cad_describe`、`cad_read`、`cad_run`
的入参已稳定，`cad_apply` 和 core 目录的组成仍是实验性。

| 工具 | 用途 |
| --- | --- |
| `cad_find(query, kind, filters, limit)` | 按中英文关键词检索条目。`filters.facts` 给定时逐条判定适用条件，不适用的排后并注明原因。 |
| `cad_describe(id, part)` | 方法返回输入 JSON Schema、`schema_sha256`、示例和 `effect`。`data/part-spec`、`data/assembly-spec`、`data/drawing-spec` 返回完整规格 schema。 |
| `cad_run(id, input, dry_run)` | 执行 `effect=read` 的方法，结果在 `result`。输入错误返回 `SPEC_INVALID`，`details.errors[].loc` 是字段路径。 |
| `cad_apply(id, input)` | 执行写工作区或驱动 CAD 的方法。 |
| `cad_read(ref, section, offset, limit)` | 分页读条目正文。 |

`cadmcp serve --tool-profile core`（stdio 或 HTTP）只列出这五个工具和常用建模、出图、审图工具。
其中 `cad_build_part`、`cad_build_assembly`、`cad_build_drawing` 的 `spec` 只声明为 object，服务端仍按原模型校验。
精简只作用于 MCP 目录，HTTP 的 REST 入口仍提供全部工具，不能把目录当权限边界。默认目录仍为 `full`。

外部包用 entry point 组 `cadmcp.registry` 挂条目（模块或对象提供 `entries()`、`read(id)`，含方法时另提供 `methods()`）。
项目专用内容只走这里。

各工具和字段的完整定义见 `interface/v1/interface.json` 与 `interface/v1/openapi.json`。
