# cad-mcp

统一 MCP 平台：AI 写设计规格（spec），平台编译成 SolidWorks / Creo 原生模型和工程图。设计文档见 `docs/DESIGN.md`。

## 开发
- `uv run pytest -q` —— 全部测试在 mock 目标上运行，不需要 CAD。
- `uv run cadmcp doctor` —— 查看可用目标。
- 出图排布随机回归：`uv run python scripts/fuzz_{plate,shaft,sheet,weld,asm,bigasm,disc}.py <种子> <个数>`（disc = 盘类：端盖/法兰/齿轮，`SPLINE=1` 齿轮花键轴孔）（板类 `EXTRA=1` 扩展特征、`CAST=1` 铸件 + 毛坯图）（bigasm = 大装配：夹具板 8–50 种支座、含子装配的分层装配）（轴类加 `EXTRA=1` 覆盖轴端螺孔/内孔/自动精度，`EXTRA2=1` 齿轮段/法兰孔等，`EXTRA3=1` 矩形花键），
  统计线压字/字压字；修好的样例加进 `tests/test_fuzz_layout.py`。
  整体重跑用 `uv run python scripts/replay.py [shaft plate ...] --seeds 1-36`（多核并行约 4 分钟，只列有问题的组合）；
  只跑受改动影响的样例：`uv run python scripts/replay.py --affected`（按 `--record` 记下的“每个样例执行过的代码行”影响表，
  只重跑执行过未提交改动处的样例；整体重跑时加 `--record` 顺带刷新影响表，分批记录会自动合并）；
  改到每张图都执行的函数（全局改动）时加探针预筛 `--probe scripts/probes/<探针>.py`：探针只算被改函数的结果、不出图，
  新旧两版结果不同的样例才完整重跑（写法见 `scripts/probes/bore_dia_place.py`）。
  能论证“只有执行过某几行的样例才会变”时用 `--anchor 文件:行号`（HEAD 版行号，可多个；`文件:行&文件:行` 表示要同时执行过）代替改动差异选样例；
  `--sample N` 从选中的样例里固定种子抽 N 个先跑看个大概，干净再跑全量。目标：一次回归 ≤ 10 分钟；
  测试可并行：`uv run pytest -q -n auto <文件>`。
- 标准接口 v1：改了 MCP 工具入参、spec 字段、错误码或能力项，要过 `tests/test_interface.py`；内容有变先升 `INTERFACE_VERSION` 次版本（只升修订号不算），在 `interface/v1/CHANGELOG.md` 加 `## <版本号>` 一节，再 `uv run cadmcp interface export`；不要手改或删除快照（见 `docs/INTERFACE.md`）。
- 适配器冻结：Inventor、NX、Solid Edge、CATIA、FreeCAD、SolveSpace 六个适配器代码和测试保留、照常可加载，但新功能只做 mock、SolidWorks、Creo；SolidWorks、Creo 真机闭环跑通后再决定恢复哪个。FreeCAD 仍被 STEP 交付复核（`step_delivery.py`、`release.py`）使用，复核路径保留，后续由几何内核替换。
- 接口实验性：标准接口 v1 中触碰 CAD 的工具和字段，未经真机验证（SolidWorks 或 Creo 任一）前是“实验性”，允许修改，改动要升次版本并记入 `interface/v1/CHANGELOG.md`；不碰 CAD 的平台工具（说明里标为实验性的除外）和已验证的部分“只加不删”。门禁只拦已登记稳定的部分，不要手改快照绕过。
- 适配器 SDK：第三方适配器只从 `cadmcp.sdk` 导入，`cadmcp adapter check <入口名|包.模块:类名>` 跑契约测试（`docs/ADAPTER_SDK.md`）；SDK 目前整体是实验性，改 `CadAdapter` 方法签名、加必需方法或删导出按上面的接口规则升次版本。
- 学习现有项目：`src/cadmcp/learn/`（scan → draft → approve，见 `docs/LEARN.md`）；适配器只提供 `learn_survey` 回读。
- 真实 CAD 适配器只能在 Windows 上运行；实机测试步骤见 `docs/WINDOWS_TEST.md`。
- 分层：`ir/`（spec 与解析，CAD 无关）→ `rules.py` / `detailing/`（规则与出图规划，CAD 无关）→
  `adapters/`（编译成原生操作并执行）→ `gateway/`（会话、策略、MCP 工具）。
  新的工程知识放在 CAD 无关层，适配器只做翻译。

## Windows / Codex
- 部署与验证步骤见 `docs/CODEX_WINDOWS.md`，节点配置见 `config/node.windows.example.yaml`。
- 真机只做 SolidWorks 和 Creo，不要在已冻结的适配器上做真机验证或新增功能。例外：SolidWorks / Creo 验收里的 STEP 复核仍用 FreeCAD 回读，配法见 `docs/WINDOWS_TEST.md`（`CADMCP_FREECAD_TEST_CONFIG`、`config/node.freecad.example.yaml`）。

## 使用 cad MCP 设计零件时
遵循 `skills/mechanical-drawing/SKILL.md`（Antigravity 等读 `.agents/skills` 的客户端经入口文件指向同一份；不读技能的客户端调用 `cad_get_workflow` 获取）。
